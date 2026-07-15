"""Entity extraction using spaCy NER.

Extracts people, organizations, dates, money, events, and academic
entities from email text. Runs locally, no API calls.
"""

import re
import logging
from functools import lru_cache
from dataclasses import dataclass, field

import spacy

logger = logging.getLogger(__name__)

COURSE_PATTERN = re.compile(r"\b([A-Z]{2,5})[\s\-_]?(\d{3,4}[A-Z]?)\b")
MONEY_PATTERN = re.compile(r"\$[\d,]+\.?\d*")


@dataclass
class ExtractedEntity:
    name: str
    type: str  # Person, Organization, Date, Money, Course, Topic, Location
    properties: dict = field(default_factory=dict)


@dataclass
class ExtractionResult:
    entities: list[ExtractedEntity]
    category: str  # academic, finance, career, social, marketing, transactional


@lru_cache(maxsize=1)
def get_nlp():
    """Load spaCy model (cached)."""
    logger.info("Loading spaCy model: en_core_web_sm")
    return spacy.load("en_core_web_sm")


# spaCy entity label → our entity type
LABEL_MAP = {
    "PERSON": "Person",
    "ORG": "Organization",
    "GPE": "Location",
    "LOC": "Location",
    "DATE": "Date",
    "TIME": "Date",
    "MONEY": "Money",
    "PRODUCT": "Product",
    "EVENT": "Event",
    "WORK_OF_ART": "Topic",
    "FAC": "Location",
}



def extract_entities(subject: str, from_addr: str | None, snippet: str | None) -> ExtractionResult:
    """Extract entities and categorize an email using spaCy NER."""
    nlp = get_nlp()

    # Combine text for NER
    text_parts = []
    if subject:
        text_parts.append(subject)
    if snippet:
        text_parts.append(snippet[:500])
    text = ". ".join(text_parts)

    entities = []
    seen_names = set()

    # spaCy NER
    doc = nlp(text)
    for ent in doc.ents:
        entity_type = LABEL_MAP.get(ent.label_)
        if not entity_type:
            continue
        name = ent.text.strip()
        if not name or len(name) < 2 or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        entities.append(ExtractedEntity(name=name, type=entity_type))

    # Course code extraction (spaCy won't catch these)
    for match in COURSE_PATTERN.finditer(text):
        code = f"{match.group(1)}-{match.group(2)}"
        if code.lower() not in seen_names:
            seen_names.add(code.lower())
            entities.append(ExtractedEntity(name=code, type="Course"))

    # Money extraction (supplement spaCy)
    for match in MONEY_PATTERN.finditer(text):
        amount = match.group()
        if amount not in seen_names:
            seen_names.add(amount)
            entities.append(ExtractedEntity(
                name=amount, type="Money", properties={"amount": amount}
            ))

    # Extract organization from sender domain
    if from_addr and "@" in from_addr:
        domain = from_addr.split("@")[-1]
        # Skip generic domains
        if domain not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com"):
            org_name = domain.split(".")[0].title()
            if org_name.lower() not in seen_names:
                seen_names.add(org_name.lower())
                entities.append(ExtractedEntity(
                    name=org_name, type="Organization",
                    properties={"domain": domain},
                ))

    # Category defaults to "general" — LLM enrichment updates it semantically during mining
    return ExtractionResult(entities=entities, category="general")
