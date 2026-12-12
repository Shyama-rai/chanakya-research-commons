"""
Research topic catalog: the single source of truth that links departments,
topics, external search queries and RSS feeds.

Both the ingestion pipeline (which papers to fetch) and the synthetic data
generator (what members are interested in) read this file, so the platform's
papers and its simulated members talk about the same research areas.

Each topic: slug (used as the tag), OpenAlex search query, arXiv category (or None).
"""
from constants import DEPARTMENTS

DEPARTMENT_TOPICS = {
    "Computer Science and Engineering": [
        ("machine-learning", "machine learning", "cs.LG"),
        ("computer-vision", "computer vision image recognition", "cs.CV"),
        ("cybersecurity", "network security intrusion detection", "cs.CR"),
    ],
    "Artificial Intelligence and Data Science": [
        ("natural-language-processing", "natural language processing language models", "cs.CL"),
        ("data-mining", "data mining frequent pattern mining", "cs.DB"),
        ("recommender-systems", "recommender systems collaborative filtering", "cs.IR"),
    ],
    "Electronics and Communication Engineering": [
        ("wireless-communication", "5G wireless communication", "eess.SP"),
        ("internet-of-things", "internet of things sensor networks", "cs.NI"),
        ("vlsi-design", "VLSI circuit design low power", "cs.AR"),
    ],
    "Mechanical Engineering": [
        ("robotics", "robot motion planning control", "cs.RO"),
        ("additive-manufacturing", "additive manufacturing 3D printing", None),
        ("renewable-energy", "renewable energy solar wind power systems", None),
    ],
    "Biotechnology": [
        ("bioinformatics", "bioinformatics genomics sequencing", "q-bio.GN"),
        ("drug-discovery", "computational drug discovery molecular", "q-bio.BM"),
        ("crispr", "CRISPR gene editing", None),
    ],
    "Economics": [
        ("development-economics", "development economics poverty India", "econ.GN"),
        ("econometrics", "econometrics causal inference", "econ.EM"),
        ("behavioral-economics", "behavioral economics decision making", None),
    ],
    "Management": [
        ("supply-chain", "supply chain management logistics", None),
        ("fintech", "fintech digital payments", "q-fin.GN"),
        ("organizational-behavior", "organizational behavior leadership", None),
    ],
    "Law": [
        ("ai-regulation", "artificial intelligence law regulation", "cs.CY"),
        ("data-privacy-law", "data protection privacy law", None),
        ("intellectual-property", "intellectual property patents", None),
    ],
}

# Vocabulary used by the synthetic generator for realistic posts and search queries.
TOPIC_KEYWORDS = {
    "machine-learning": ["gradient boosting", "self-supervised learning", "model interpretability", "transfer learning"],
    "computer-vision": ["object detection", "image segmentation", "vision transformers", "medical imaging"],
    "cybersecurity": ["intrusion detection", "malware classification", "phishing detection", "zero trust"],
    "natural-language-processing": ["large language models", "machine translation", "Indian languages", "text classification"],
    "data-mining": ["frequent itemsets", "association rules", "clustering", "outlier detection"],
    "recommender-systems": ["collaborative filtering", "matrix factorization", "cold start", "session-based recommendation"],
    "wireless-communication": ["5G", "massive MIMO", "beamforming", "channel estimation"],
    "internet-of-things": ["sensor networks", "edge computing", "smart agriculture", "LoRaWAN"],
    "vlsi-design": ["low power design", "FPGA", "hardware accelerators", "chip verification"],
    "robotics": ["motion planning", "SLAM", "reinforcement learning for control", "humanoid robots"],
    "additive-manufacturing": ["3D printing", "metal powder bed fusion", "topology optimization", "process monitoring"],
    "renewable-energy": ["solar photovoltaics", "wind forecasting", "battery storage", "microgrids"],
    "bioinformatics": ["genome assembly", "single-cell RNA sequencing", "protein structure", "variant calling"],
    "drug-discovery": ["molecular docking", "virtual screening", "graph neural networks for molecules", "ADMET prediction"],
    "crispr": ["gene editing", "Cas9", "base editing", "off-target effects"],
    "development-economics": ["poverty measurement", "microfinance", "rural employment", "randomized control trials"],
    "econometrics": ["causal inference", "difference-in-differences", "instrumental variables", "panel data"],
    "behavioral-economics": ["nudges", "loss aversion", "time preferences", "choice architecture"],
    "supply-chain": ["inventory optimization", "logistics networks", "demand forecasting", "supplier risk"],
    "fintech": ["UPI digital payments", "credit scoring", "blockchain", "financial inclusion"],
    "organizational-behavior": ["leadership", "employee engagement", "remote work", "team dynamics"],
    "ai-regulation": ["AI governance", "algorithmic accountability", "EU AI Act", "AI liability"],
    "data-privacy-law": ["DPDP Act", "GDPR", "consent management", "data localisation"],
    "intellectual-property": ["patents", "copyright", "trade secrets", "AI-generated works"],
}

# Departments whose members often work across boundaries (used for cross-department interests).
RELATED_DEPARTMENTS = {
    "Computer Science and Engineering": ["Artificial Intelligence and Data Science", "Electronics and Communication Engineering"],
    "Artificial Intelligence and Data Science": ["Computer Science and Engineering", "Biotechnology", "Law"],
    "Electronics and Communication Engineering": ["Computer Science and Engineering", "Mechanical Engineering"],
    "Mechanical Engineering": ["Electronics and Communication Engineering", "Management"],
    "Biotechnology": ["Artificial Intelligence and Data Science"],
    "Economics": ["Management", "Law"],
    "Management": ["Economics", "Artificial Intelligence and Data Science"],
    "Law": ["Artificial Intelligence and Data Science", "Economics"],
}

# Curated RSS feeds (checked to respond on 2026-11-26). Each is linked to a topic slug.
RSS_FEEDS = [
    ("MIT News - Artificial Intelligence", "https://news.mit.edu/rss/topic/artificial-intelligence2", "machine-learning"),
    ("ScienceDaily - Artificial Intelligence", "https://www.sciencedaily.com/rss/computers_math/artificial_intelligence.xml", "machine-learning"),
    ("ScienceDaily - Robotics", "https://www.sciencedaily.com/rss/computers_math/robotics.xml", "robotics"),
    ("ScienceDaily - Biotechnology", "https://www.sciencedaily.com/rss/plants_animals/biotechnology.xml", "bioinformatics"),
    ("ScienceDaily - Genetics", "https://www.sciencedaily.com/rss/plants_animals/genetics.xml", "crispr"),
    ("ScienceDaily - Economics", "https://www.sciencedaily.com/rss/science_society/economics.xml", "behavioral-economics"),
    ("Berkeley AI Research Blog", "https://bair.berkeley.edu/blog/feed.xml", "machine-learning"),
    ("Google Research Blog", "https://research.google/blog/rss/", "natural-language-processing"),
    ("MIT Technology Review", "https://www.technologyreview.com/feed/", "ai-regulation"),
    ("Nature - Latest Research", "https://www.nature.com/nature.rss", "bioinformatics"),
]

assert set(DEPARTMENT_TOPICS) == set(DEPARTMENTS), "every department needs topics"


def all_topics():
    """[(department, slug, query, arxiv_category), ...]"""
    return [(dept, slug, query, cat) for dept, topics in DEPARTMENT_TOPICS.items() for slug, query, cat in topics]


def topic_slugs():
    return [slug for _, slug, _, _ in all_topics()]


def topic_department():
    return {slug: dept for dept, slug, _, _ in all_topics()}


def topic_query(slug):
    for _, s, query, _ in all_topics():
        if s == slug:
            return query
    return slug.replace("-", " ")
