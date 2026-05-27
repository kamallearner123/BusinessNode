# ==========================================
# INSTALL REQUIRED PACKAGES
# ==========================================
# pip install openai langchain langchain-community
# pip install beautifulsoup4 python-dotenv
# ==========================================

# ==========================================
# IMPORTS
# ==========================================
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from langchain_community.document_loaders import RecursiveUrlLoader
from openai import OpenAI, OpenAIError

# ==========================================
# ENVIRONMENT & LOGGING SETUP
# ==========================================
load_dotenv()  # Load API key from .env file (never hardcode keys)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("business_explorer.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURATION
# ==========================================
CONFIG = {
    "scraper": {
        "max_depth": 2,
        "max_pages": 20,          # Guard against enormous sites
        "max_chars_per_page": 4000,
        "min_content_length": 100, # Skip pages with near-empty content
    },
    "llm": {
        "model": "gpt-4.1-mini",
        "temperature": 0.3,
        "max_tokens": 2000,
        "max_prompt_chars": 40_000, # Stay within context window
        "retry_attempts": 3,
        "retry_delay_seconds": 5,
    },
    "output": {
        "directory": "outputs",
    },
}

# ==========================================
# JSON SCHEMA (single source of truth)
# ==========================================
BUSINESS_INTEL_SCHEMA = {
    "company": {
        "name": "",
        "focus_domains": [],
        "current_capabilities": [],
        "target_goals": [],
    },
    "sources": {
        "websites": [],
        "blogs": [],
        "standards": [],
        "research_topics": [],
    },
    "product_idea": {
        "name": "",
        "description": "",
        "target_market": [],
        "expected_features": [],
    },
}

# ==========================================
# OPENAI CLIENT
# ==========================================
def get_openai_client() -> OpenAI:
    """Create OpenAI client from environment variable."""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        logger.error("OPENAI_API_KEY not found. Set it in a .env file or environment.")
        sys.exit(1)
    return OpenAI(api_key=api_key)


# ==========================================
# USER INPUT — WITH VALIDATION
# ==========================================
def get_user_input() -> tuple[str, str]:
    """Prompt for company name and URL, with basic validation."""
    company_name = input("Enter Company Name: ").strip()
    if not company_name:
        logger.error("Company name cannot be empty.")
        sys.exit(1)

    website_url = input("Enter Website URL: ").strip()
    if not website_url.startswith(("http://", "https://")):
        logger.error("URL must start with http:// or https://")
        sys.exit(1)

    return company_name, website_url


# ==========================================
# WEBSITE SCRAPER
# ==========================================
def clean_text(text: str) -> str:
    """Collapse whitespace and strip boilerplate noise."""
    text = re.sub(r"\s+", " ", text)  # Collapse whitespace
    text = re.sub(r"(cookie|privacy policy|all rights reserved).{0,80}", "", text, flags=re.IGNORECASE)
    return text.strip()


def scrape_website(base_url: str) -> list[dict]:
    """
    Crawl the website and return a list of deduplicated page records.
    Each record: {"source": url, "content": cleaned_text}
    """
    cfg = CONFIG["scraper"]
    logger.info("Starting website crawl: %s (depth=%d)", base_url, cfg["max_depth"])

    try:
        loader = RecursiveUrlLoader(
            base_url,
            max_depth=cfg["max_depth"],
            extractor=lambda x: BeautifulSoup(x, "html.parser").get_text(separator=" "),
        )
        docs = loader.load()
    except Exception as exc:
        logger.error("Failed to crawl %s: %s", base_url, exc)
        return []

    seen_content: set[str] = set()
    website_data: list[dict] = []

    for doc in docs[: cfg["max_pages"]]:
        content = clean_text(doc.page_content)[: cfg["max_chars_per_page"]]

        # Skip thin or duplicate pages
        if len(content) < cfg["min_content_length"]:
            continue
        fingerprint = content[:200]
        if fingerprint in seen_content:
            continue
        seen_content.add(fingerprint)

        website_data.append({
            "source": doc.metadata.get("source", "unknown"),
            "content": content,
        })

    logger.info("Scraped %d unique pages.", len(website_data))
    return website_data


# ==========================================
# PROMPT BUILDER
# ==========================================
def build_prompts(company_name: str, website_data: list[dict]) -> tuple[str, str]:
    """Build system and user prompts, truncating if needed."""
    system_prompt = f"""
You are a Business Intelligence AI.
Analyze the provided company website data for: {company_name}

Return ONLY valid JSON — no markdown, no backticks, no explanation.

Required schema:
{json.dumps(BUSINESS_INTEL_SCHEMA, indent=2)}

Rules:
- All list fields must be actual lists (even if only one item).
- "name" fields must be non-empty strings.
- "focus_domains" should list the company's core business areas.
- "research_topics" should list topics relevant for future research.
- "expected_features" should be specific, actionable feature descriptions.
""".strip()

    raw_payload = json.dumps(
        {"company_name": company_name, "website_data": website_data},
        indent=2,
        ensure_ascii=False,
    )

    # Truncate gracefully if payload is too large
    max_chars = CONFIG["llm"]["max_prompt_chars"]
    if len(raw_payload) > max_chars:
        logger.warning("Payload too large (%d chars). Truncating to %d.", len(raw_payload), max_chars)
        raw_payload = raw_payload[:max_chars] + "\n... [truncated]"

    user_prompt = f"Analyze this company website data and return the JSON:\n\n{raw_payload}"
    return system_prompt, user_prompt


# ==========================================
# LLM CALL — WITH RETRY & VALIDATION
# ==========================================
def extract_json(text: str) -> Optional[str]:
    """Strip markdown fences and extract raw JSON string."""
    text = text.strip()
    # Remove ```json ... ``` or ``` ... ```
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def validate_schema(data: dict) -> bool:
    """Check that required top-level keys exist with correct types."""
    required_keys = {
        "company": dict,
        "sources": dict,
        "product_idea": dict,
    }
    for key, expected_type in required_keys.items():
        if key not in data or not isinstance(data[key], expected_type):
            logger.warning("Schema validation: missing or wrong type for '%s'", key)
            return False
    return True


def call_llm(client: OpenAI, system_prompt: str, user_prompt: str) -> dict:
    """
    Call the LLM with retries. Returns a validated dict or raises RuntimeError.
    """
    cfg = CONFIG["llm"]

    for attempt in range(1, cfg["retry_attempts"] + 1):
        logger.info("LLM call attempt %d/%d ...", attempt, cfg["retry_attempts"])
        try:
            response = client.chat.completions.create(
                model=cfg["model"],
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=cfg["temperature"],
                max_tokens=cfg["max_tokens"],
            )
            raw_text = response.choices[0].message.content
            clean = extract_json(raw_text)
            data = json.loads(clean)

            if not validate_schema(data):
                raise ValueError("Response does not match expected schema.")

            logger.info("LLM call succeeded on attempt %d.", attempt)
            return data

        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("Attempt %d — JSON/schema error: %s", attempt, exc)
        except OpenAIError as exc:
            logger.warning("Attempt %d — OpenAI API error: %s", attempt, exc)

        if attempt < cfg["retry_attempts"]:
            time.sleep(cfg["retry_delay_seconds"])

    raise RuntimeError(f"LLM failed after {cfg['retry_attempts']} attempts.")


# ==========================================
# OUTPUT — SAVE & METADATA
# ==========================================
def save_output(company_name: str, data: dict) -> Path:
    """
    Save the generated JSON with metadata to the output directory.
    Returns the path of the saved file.
    """
    out_dir = Path(CONFIG["output"]["directory"])
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(r"[^\w\-]", "_", company_name)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{safe_name}_business_profile_{timestamp}.json"
    output_path = out_dir / filename

    # Wrap with metadata for traceability
    output_payload = {
        "metadata": {
            "company_name": company_name,
            "generated_at": datetime.now().isoformat(),
            "model": CONFIG["llm"]["model"],
            "schema_version": "1.0",
        },
        "business_profile": data,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2, ensure_ascii=False)

    logger.info("Output saved: %s", output_path)
    return output_path


# ==========================================
# MAIN PIPELINE
# ==========================================
def run_pipeline(company_name: str, website_url: str) -> Optional[Path]:
    """
    Full pipeline: scrape → prompt → LLM → validate → save.
    Returns the output file path on success, None on failure.
    """
    client = get_openai_client()

    # Step 1: Scrape
    logger.info("=== Step 1: Website Scraping ===")
    website_data = scrape_website(website_url)
    if not website_data:
        logger.error("No content scraped. Aborting.")
        return None

    # Step 2: Build prompts
    logger.info("=== Step 2: Building Prompts ===")
    system_prompt, user_prompt = build_prompts(company_name, website_data)

    # Step 3: LLM call
    logger.info("=== Step 3: LLM Structured Extraction ===")
    try:
        result = call_llm(client, system_prompt, user_prompt)
    except RuntimeError as exc:
        logger.error("Pipeline aborted: %s", exc)
        return None

    # Step 4: Save
    logger.info("=== Step 4: Saving Output ===")
    output_path = save_output(company_name, result)

    logger.info("=== Pipeline Complete ===")
    print("\nGenerated JSON:\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"\nSaved to: {output_path}")

    return output_path


# ==========================================
# ENTRY POINT
# ==========================================
if __name__ == "__main__":
    company_name, website_url = get_user_input()
    run_pipeline(company_name, website_url)