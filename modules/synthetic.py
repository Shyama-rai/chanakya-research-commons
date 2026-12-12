"""
Synthetic university activity generator (PDF: "Data sources and dummy data").

Creates realistic, internally consistent members and activity on top of the
ingested paper corpus, and PLANTS known patterns whose answers are written to a
separate ground-truth file (never into the app database):

  * duplicate papers (title/abstract/year perturbations)  -> evaluates F5 dedup
  * author name variants ("Yann LeCun" -> "Y. LeCun")      -> evaluates F5 record linking
  * spam accounts and a scraper bot                         -> evaluates F7 spam/anomaly flags
  * topic spikes (a burst of activity on one topic)         -> evaluates F7 spike alerts
  * co-save bundles (papers usually saved together)         -> evaluates F6 association rules

Realism rules:
  * interests follow departments (plus some cross-department interests);
  * members save/view papers in their own areas, mostly the popular ones;
  * activity varies by weekday, semester phase, exams and holidays;
  * time always moves forward: join -> view -> save, post -> comment -> reply,
    nobody acts before joining, nothing happens after the end date.

Everything is driven by one random seed, so the same seed + same corpus gives
exactly the same data (reproducible).
"""
import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
import random

import numpy as np
from werkzeug.security import generate_password_hash

from models import (ActivityEvent, AssistantQuery, Collection, CollectionItem, Comment, FollowTag, FollowUser, Paper, PaperAuthor,
                    PaperSource, Post, PostAttachment, SavedPaper, SpamFlag, Tag, Upvote, User, db, paper_tags, post_tags,
                    user_tags)
from modules.catalog import DEPARTMENT_TOPICS, RELATED_DEPARTMENTS, TOPIC_KEYWORDS, topic_department, topic_query
from modules.utils import get_or_create_tags

SYNTHETIC_DOMAIN = "chanakya.test"        # reserved .test domain: clearly not real addresses
DUPLICATE_SOURCE = "partner_repository"   # the 'source' label given to planted duplicate records


@dataclass
class SynthConfig:
    seed: int = 42
    start: date = date(2026, 5, 15)
    end: date = date(2026, 11, 24)
    faculty_per_dept: int = 2
    researchers_per_dept: int = 1
    students_per_dept: int = 5
    newcomers: int = 4
    posts: int = 700
    comments: int = 1900
    saves: int = 2000
    views: int = 8500
    searches: int = 3000
    duplicates: int = 40
    spikes: list = field(default_factory=lambda: [["fintech", "2026-07-06"], ["crispr", "2026-08-17"],
                                                  ["ai-regulation", "2026-10-12"]])
    spike_days: int = 7
    spike_posts: int = 20
    spike_searches: int = 60
    spike_views: int = 60
    spike_saves: int = 25
    spam_promo: int = 3
    spam_subtle: int = 2
    scraper_bots: int = 1
    bundles_per_topic: int = 2


# ---------------------------------------------------------------------------
# Word lists and text templates
# ---------------------------------------------------------------------------
FIRST_NAMES = [
    "Aarav", "Aditi", "Akash", "Ananya", "Anil", "Anjali", "Arjun", "Bhavana", "Chetan", "Deepa", "Dev", "Divya",
    "Farhan", "Gauri", "Harish", "Ishaan", "Jaya", "Karthik", "Kavya", "Kiran", "Lakshmi", "Madhav", "Meera",
    "Mohan", "Nandini", "Naveen", "Neha", "Nikhil", "Pooja", "Pradeep", "Priya", "Rahul", "Rajesh", "Ramya",
    "Ravi", "Rohan", "Sahana", "Sameer", "Sandeep", "Sanjana", "Shreya", "Siddharth", "Sneha", "Sunil", "Swathi",
    "Tanvi", "Uday", "Varun", "Vidya", "Vikram", "Yash", "Zoya", "Abhishek", "Bhavya", "Chaitra", "Darshan",
    "Esha", "Gopal", "Hema", "Irfan", "Keerthi", "Manoj", "Nisha", "Pavan", "Rekha", "Suresh", "Tejas", "Usha",
]
LAST_NAMES = [
    "Sharma", "Rao", "Iyer", "Reddy", "Nair", "Kulkarni", "Patil", "Gowda", "Menon", "Shetty", "Hegde", "Joshi",
    "Bhat", "Kumar", "Singh", "Das", "Mukherjee", "Banerjee", "Pillai", "Naidu", "Verma", "Gupta", "Agarwal",
    "Mehta", "Desai", "Chatterjee", "Krishnan", "Subramanian", "Shah", "Khan", "Fernandes", "Pai", "Kamath",
    "Murthy", "Prasad", "Rajan", "Srinivasan", "Varghese", "Thomas", "Ahmed", "Mishra", "Pandey", "Saxena",
]
DEPT_SHORT = {
    "Computer Science and Engineering": "CSE", "Artificial Intelligence and Data Science": "AI & DS",
    "Electronics and Communication Engineering": "ECE", "Mechanical Engineering": "Mechanical",
    "Biotechnology": "Biotech", "Economics": "Economics", "Management": "Management", "Law": "Law",
}

POST_TEMPLATES = [
    ("Looking for collaborators on {kw}",
     "I am starting a project on {kw} as part of my work in {topic}. Is anyone in {dept} or other departments "
     "working on similar problems? Happy to share notes, code and datasets."),
    ("Reading group: {paper_short}",
     "This week our reading group is discussing \"{paper}\". It is a good entry point to {query}. "
     "Join us on Thursday at 4 pm in the library seminar room."),
    ("Question about {kw}",
     "Has anyone tried {kw} for {kw2}? I keep running into problems with the evaluation setup and would love "
     "pointers to strong baselines in {topic}."),
    ("Can {kw} work in the Indian context?",
     "I think {kw} could help with problems we see in India, but most published work uses Western datasets. "
     "Curious what people working on {topic} think about data availability here."),
    ("Summary of \"{paper_short}\"",
     "Key takeaways from \"{paper}\": the authors study {query}, compare against strong baselines and report "
     "clear gains. Limitations: small datasets and few ablations. Worth reading if you work on {kw}."),
    ("Dataset recommendations for {kw}?",
     "I need an open dataset for {kw} experiments. Requirements: well documented, permissive licence and "
     "ideally some Indian data. Any suggestions from the {topic} folks?"),
    ("Seminar: recent advances in {topic}",
     "Our department is hosting a talk on {kw} and {kw2} next week. Slides and the reading list will be "
     "shared here afterwards."),
    ("Negative results with {kw}",
     "I spent a month trying {kw} on our {topic} problem and it did not beat a simple baseline. Sharing my "
     "notes so others can avoid the same traps. Has anyone seen similar behaviour?"),
    ("Good survey papers on {query}?",
     "I am new to {topic} and looking for survey or tutorial papers that explain {kw} from the ground up."),
    ("Thesis idea: {kw} meets {kw2}",
     "For my thesis I want to combine {kw} with {kw2}. Is this too ambitious for one semester? Feedback welcome."),
    ("Interesting paper on {kw}",
     "Just finished \"{paper}\". The approach to {kw} is simple but effective, and the code is available. "
     "Could be useful for anyone in {topic}."),
    ("Reproducibility issues in {topic}",
     "Has anyone managed to reproduce the main results of \"{paper_short}\"? My numbers for {kw} are noticeably lower."),
]
PAPER_TEMPLATES = {1, 4, 10, 11}  # templates that mention a paper (it is attached)

COMMENT_TEMPLATES = [
    "Great point. We tried {kw} last semester and saw similar results.",
    "Have you looked at work on {kw2}? It addresses part of this problem.",
    "I would be interested in collaborating on this.",
    "Thanks for sharing! Adding this to my reading list.",
    "The evaluation section is the weakest part in my view; the baselines for {kw} are outdated.",
    "Our lab has a dataset that might help with {kw}. Message me.",
    "Is there a code repository for this?",
    "This connects nicely with {query}.",
    "Can you share the slides after the session?",
    "I disagree slightly: {kw} works well only when data is plentiful.",
    "Useful summary, thank you. The limitations section is spot on.",
    "We should organise a small workshop on {topic} next month.",
    "Do you know of any Indian datasets for this?",
    "I ran into the same issue. Normalising the inputs helped in my case.",
    "Following this thread; very relevant to my thesis on {kw}.",
    "A survey from last year covers {kw} quite well, I will post the link.",
]
REPLY_TEMPLATES = [
    "@{name} agreed, that matches my experience.",
    "@{name} thanks, I will try that.",
    "@{name} could you share the reference?",
    "@{name} good question. I think the answer depends on the dataset size.",
    "@{name} yes, happy to collaborate. Let us meet this week.",
    "@{name} interesting, I had not considered {kw}.",
    "@{name} I tried that too; it did not help much for {kw}.",
    "@{name} +1, this would be valuable for the whole {topic} group.",
]
PROMO_TEMPLATES = [
    "Get your thesis written in 3 days!!! Guaranteed approval. Visit {link}",
    "Earn Rs 50,000 per week from home, no experience needed. Register now: {link}",
    "Cheap plagiarism-free assignments for ALL subjects. WhatsApp us or visit {link}",
    "Buy publication in Scopus journals - fast acceptance - {link}",
    "Limited offer!!! Research paper writing service, 70% discount: {link}",
]
SUBTLE_TEMPLATES = [
    "Interesting discussion on {kw}. We also offer editing support for papers on {topic}, see {link}",
    "For anyone working on {kw}, this resource helped me a lot: {link}",
    "Great thread. Students struggling with {topic} assignments can get help at {link}",
]
NOTE_TEMPLATES = [
    "Key reference for my literature review.", "Compare with the baseline in chapter 2.",
    "Good related-work section.", "Method could be adapted to our dataset.", "Read again before the seminar.",
    "Check the appendix for hyperparameters.", "Possible citation for the thesis introduction.",
]
SEARCH_SUFFIXES = ["", "", "", " survey", " dataset", " india", " tutorial", " 2025", " deep learning", " review"]

WEEKDAY_FACTOR = [1.10, 1.15, 1.15, 1.10, 0.95, 0.50, 0.40]  # Monday ... Sunday
HOUR_WEIGHTS = np.array([0.2, 0.1, 0.05, 0.05, 0.05, 0.1, 0.3, 0.6, 1.0, 1.4, 1.6, 1.6,
                         1.2, 1.3, 1.5, 1.5, 1.4, 1.2, 1.0, 1.1, 1.3, 1.3, 1.0, 0.6])
HOUR_P = HOUR_WEIGHTS / HOUR_WEIGHTS.sum()


def semester_factor(d):
    """Indian academic year: summer break, odd semester, mid-sem exams, Diwali, end-sem exams."""
    if d < date(d.year, 8, 1):
        return 0.55                      # summer break
    if date(d.year, 9, 21) <= d <= date(d.year, 10, 3):
        return 0.70                      # mid-semester exams
    if date(d.year, 11, 7) <= d <= date(d.year, 11, 9):
        return 0.40                      # Diwali holidays (8 Nov 2026)
    if d >= date(d.year, 11, 16):
        return 0.75                      # end-semester exams
    return 1.05                          # regular teaching weeks


# ---------------------------------------------------------------------------
# Clock: samples realistic timestamps
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, cfg, rng, nprng):
        self.cfg, self.rng, self.nprng = cfg, rng, nprng
        self.days = [cfg.start + timedelta(days=i) for i in range((cfg.end - cfg.start).days + 1)]
        week_noise, weights = {}, []
        for d in self.days:
            week = d.isocalendar()[:2]
            if week not in week_noise:
                week_noise[week] = rng.lognormvariate(0, 0.15)
            weights.append(WEEKDAY_FACTOR[d.weekday()] * semester_factor(d) * week_noise[week])
        self.weights = np.array(weights)
        self.start_dt = datetime.combine(cfg.start, time(0, 0))
        self.end_dt = datetime.combine(cfg.end, time(23, 59))

    def index(self, dt):
        return min(max((dt.date() - self.cfg.start).days, 0), len(self.days) - 1)

    def at_day(self, day):
        hour = int(self.nprng.choice(24, p=HOUR_P))
        return datetime.combine(day, time(hour, self.rng.randint(0, 59), self.rng.randint(0, 59)))

    def sample(self, after=None, until=None):
        """Random activity-weighted moment after `after` (and before `until`), or None if impossible."""
        lo = 0 if after is None or after < self.start_dt else self.index(after)
        hi = len(self.days) - 1 if until is None else self.index(until)
        if after is not None and after > self.end_dt or lo > hi:
            return None
        w = self.weights[lo:hi + 1]
        day = self.days[lo + int(self.nprng.choice(len(w), p=w / w.sum()))]
        dt = self.at_day(day)
        if after is not None and dt <= after:
            dt = after + timedelta(minutes=self.rng.randint(5, 600))
        if dt > self.end_dt or (until is not None and dt > until):
            return None
        return dt

    def later(self, base, mean_hours):
        """`base` plus an exponentially distributed delay (most responses come quickly)."""
        dt = base + timedelta(seconds=int((self.rng.expovariate(1 / mean_hours) + 0.05) * 3600))
        return dt if dt <= self.end_dt else None


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------
class Generator:
    def __init__(self, cfg, password, log=print):
        self.cfg, self.log = cfg, log
        self.rng = random.Random(cfg.seed)
        self.nprng = np.random.default_rng(cfg.seed)
        self.clock = Clock(cfg, self.rng, self.nprng)
        self.password_hash = generate_password_hash(password)
        self.topic_dept = topic_department()
        self.members = []          # dicts describing every synthetic member
        self.events = []           # activity_event rows (dicts) to insert at the end
        self.gt = {"seed": cfg.seed, "config": _jsonable(asdict(cfg))}

    # ----- helpers ----------------------------------------------------------
    def wchoice(self, items, weights):
        weights = np.asarray(weights, dtype=float)
        return items[int(self.nprng.choice(len(items), p=weights / weights.sum()))]

    def event(self, member, kind, target_type=None, target_id=None, when=None, query=None):
        self.events.append({"user": member, "event_type": kind, "target_type": target_type,
                            "target_id": target_id, "query_text": query, "created_at": when})

    def fill(self, template, topic, paper=None, kws=None):
        """Fill a text template. Pass the same `kws` to the title and body so they mention the same methods."""
        kw, kw2 = kws or self.rng.sample(TOPIC_KEYWORDS[topic], 2)
        title = paper["title"] if paper else ""
        short = title if len(title) <= 70 else title[:67].rsplit(" ", 1)[0] + "..."
        name = topic.replace("-", " ")
        return template.format(kw=kw, kw2=kw2, topic=name, query=name, dept=DEPT_SHORT[self.topic_dept[topic]],
                               paper=title, paper_short=short, name="", link="")

    # ----- 1. corpus --------------------------------------------------------
    def load_corpus(self):
        rows = (db.session.query(paper_tags.c.paper_id, Tag.name, Paper.cited_by_count, Paper.title)
                .join(Tag, Tag.id == paper_tags.c.tag_id).join(Paper, Paper.id == paper_tags.c.paper_id)
                .filter(Paper.canonical_id.is_(None)).order_by(paper_tags.c.paper_id, paper_tags.c.tag_id).all())
        self.papers = {}
        by_topic = defaultdict(list)
        for pid, topic, cited, title in rows:
            if topic in TOPIC_KEYWORDS:
                self.papers.setdefault(pid, {"id": pid, "title": title, "topic": topic, "cited": cited or 0})
                by_topic[topic].append(pid)
        missing = [t for t in TOPIC_KEYWORDS if len(by_topic[t]) < 3]
        if missing:
            raise RuntimeError(f"Not enough papers for topics: {', '.join(missing)}. Run ingestion first.")
        # Popularity inside a topic: a few 'hit' papers, a long tail (Zipf), boosted by citations.
        self.pool = {}
        for topic, ids in by_topic.items():
            ids = sorted(set(ids))
            order = ids[:]
            self.rng.shuffle(order)
            weight = {pid: (1 / (rank + 1) ** 0.9) * (1 + math.log1p(self.papers[pid]["cited"]) / 5)
                      for rank, pid in enumerate(order)}
            self.pool[topic] = (ids, [weight[i] for i in ids])
        self.log(f"  corpus: {len(self.papers)} topic-tagged papers across {len(by_topic)} topics")

    def pick_paper(self, topic):
        ids, weights = self.pool[topic]
        return self.wchoice(ids, weights)

    # ----- 2. members -------------------------------------------------------
    def unique_name(self, used):
        while True:
            name = f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(LAST_NAMES)}"
            if name not in used:
                used.add(name)
                return name

    def make_member(self, name, dept, role, created, interests, activity, kind="regular"):
        first, last = name.lower().split(" ", 1)
        n = sum(1 for m in self.members if m["name"] == name) + len(self.members)
        email = f"{first}.{last.replace(' ', '')}{n:02d}@{SYNTHETIC_DOMAIN}"
        topics_text = " and ".join(topic_query(t) for t in interests[:2])
        kw = self.rng.choice(TOPIC_KEYWORDS[interests[0]])
        member = {"name": name, "email": email, "department": dept, "role": role, "created_at": created,
                  "interests": interests, "activity": activity, "kind": kind,
                  "research_interests": f"My research focuses on {topics_text}, especially {kw}.",
                  "bio": {"faculty": f"Faculty member, {dept}.", "researcher": f"Research fellow, {dept}.",
                          "student": f"Student, {dept}."}.get(role, "")}
        self.members.append(member)
        return member

    def generate_members(self):
        cfg, used = self.cfg, set()
        for dept, topics in DEPARTMENT_TOPICS.items():
            slugs = [t[0] for t in topics]
            roles = (["faculty"] * cfg.faculty_per_dept + ["researcher"] * cfg.researchers_per_dept
                     + ["student"] * cfg.students_per_dept)
            for role in roles:
                interests = self.rng.sample(slugs, 3 if role == "faculty" else 2)
                if self.rng.random() < 0.35:  # interdisciplinary interest
                    other = self.rng.choice(RELATED_DEPARTMENTS[dept])
                    interests.append(self.rng.choice([t[0] for t in DEPARTMENT_TOPICS[other]]))
                if role == "student" and self.rng.random() < 0.2:
                    created = self.clock.sample(until=self.clock.start_dt + timedelta(days=90))
                else:
                    created = self.clock.start_dt - timedelta(days=self.rng.randint(10, 400), hours=self.rng.randint(0, 23))
                factor = {"faculty": 0.8, "researcher": 1.3, "student": 1.0}[role]
                self.make_member(self.unique_name(used), dept, role, created, interests,
                                 self.rng.lognormvariate(0, 0.7) * factor)
        newcomer_start = self.clock.end_dt - timedelta(days=10)
        for _ in range(cfg.newcomers):
            dept = self.rng.choice(list(DEPARTMENT_TOPICS))
            interests = self.rng.sample([t[0] for t in DEPARTMENT_TOPICS[dept]], 2)
            created = self.clock.sample(after=newcomer_start) or newcomer_start
            self.make_member(self.unique_name(used), dept, "student", created, interests, 0.0, kind="newcomer")
        self.used_names = used

    # ----- 3. planted duplicates + author variants --------------------------
    def plant_duplicates(self):
        candidates = (Paper.query.filter(Paper.item_type == "paper", Paper.source == "openalex",
                                         Paper.abstract.isnot(None), db.func.length(Paper.title) > 25)
                      .order_by(Paper.id).all())
        candidates = [p for p in candidates if p.id in self.papers and
                      PaperAuthor.query.filter_by(paper_id=p.id).count() >= 2]
        chosen = self.rng.sample(candidates, min(self.cfg.duplicates, len(candidates)))
        self.duplicates, variants = [], []
        self.dup_of = {}
        for original in sorted(chosen, key=lambda p: p.id):
            title, changes = perturb_title(original.title, self.rng)
            abstract = original.abstract
            r = self.rng.random()
            if r < 0.2:
                abstract = None
                changes.append("abstract_missing")
            elif r < 0.6:
                words = abstract.split()
                abstract = " ".join(words[: max(20, int(len(words) * self.rng.uniform(0.8, 0.95)))])
                changes.append("abstract_truncated")
            year = original.publication_year
            if year and self.rng.random() < 0.2:
                year += self.rng.choice([-1, 1])
                changes.append("year_shifted")
            authors = PaperAuthor.query.filter_by(paper_id=original.id).order_by(PaperAuthor.position).limit(6).all()
            variant_names = [author_variant(a.raw_name, self.rng) for a in authors]
            dup = Paper(title=title, abstract=abstract, authors=", ".join(variant_names), publication_year=year,
                        venue=original.venue, item_type="paper", source=DUPLICATE_SOURCE,
                        created_at=self.clock.sample() or self.clock.start_dt)
            dup.tags = list(original.tags)
            db.session.add(dup)
            db.session.flush()
            db.session.add(PaperSource(paper_id=dup.id, source=DUPLICATE_SOURCE,
                                       external_id=f"PR-{self.rng.randint(10**6, 10**7 - 1)}"))
            for pos, (a, vname) in enumerate(zip(authors, variant_names)):
                db.session.add(PaperAuthor(paper_id=dup.id, author_id=None, raw_name=vname, position=pos))
                variants.append({"paper_id": dup.id, "position": pos, "raw_name": vname,
                                 "true_author_id": a.author_id, "true_name": a.raw_name,
                                 "changed": vname != a.raw_name})
            self.duplicates.append({"duplicate_id": dup.id, "original_id": original.id,
                                    "duplicate_title": title, "original_title": original.title,
                                    "perturbations": changes})
            topic = self.papers[original.id]["topic"]
            self.papers[dup.id] = {"id": dup.id, "title": title, "topic": topic, "cited": 0}
            self.dup_of[original.id] = dup.id
        self.gt["duplicates"] = self.duplicates
        self.gt["author_variants"] = variants
        self.log(f"  planted {len(self.duplicates)} duplicate papers, "
                 f"{sum(v['changed'] for v in variants)} author name variants")

    # ----- 4. follows -------------------------------------------------------
    def generate_follows(self):
        self.follows, self.topic_follows = [], []
        regulars = [m for m in self.members if m["kind"] == "regular"]
        for m in regulars:
            k = min(3 + int(m["activity"] * 5), 15)
            others = [o for o in self.members if o is not m and o["kind"] in ("regular", "newcomer")]
            weights = []
            for o in others:
                w = 0.3
                if o["department"] == m["department"]:
                    w += 3
                if set(o["interests"]) & set(m["interests"]):
                    w += 2
                if o["role"] == "faculty":
                    w *= 2
                weights.append(w)
            targets = set()
            for _ in range(k * 3):
                if len(targets) >= k:
                    break
                targets.add(self.wchoice(range(len(others)), weights))
            for idx in sorted(targets):
                o = others[idx]
                when = self.clock.sample(after=max(m["created_at"], o["created_at"]))
                if when:
                    self.follows.append((m, o, when))
                    self.event(m, "follow", "user", o, when)
            for topic in self.rng.sample(m["interests"], min(len(m["interests"]), self.rng.randint(1, 2))):
                when = self.clock.sample(after=m["created_at"])
                if when:
                    self.topic_follows.append((m, topic, when))
                    self.event(m, "follow", "tag", topic, when)

    # ----- 5. saves, bundles, notes, collections ----------------------------
    def plant_bundles(self):
        self.bundles = []
        for topic, (ids, weights) in self.pool.items():
            top = [pid for _, pid in sorted(zip(weights, ids), reverse=True)[:12]]
            self.rng.shuffle(top)
            for b in range(self.cfg.bundles_per_topic):
                bundle = sorted(top[b * 3:(b + 1) * 3])
                if len(bundle) == 3:
                    self.bundles.append({"topic": topic, "paper_ids": bundle})
        self.bundle_of = {pid: b["paper_ids"] for b in self.bundles for pid in b["paper_ids"]}
        self.gt["co_save_bundles"] = self.bundles

    def add_save(self, m, pid, when, saved_set):
        if (id(m), pid) in saved_set or when is None:
            return False
        saved_set.add((id(m), pid))
        # Look at the paper before saving it.
        view_time = when - timedelta(minutes=self.rng.randint(1, 3 * 24 * 60))
        if view_time > m["created_at"] and view_time >= self.clock.start_dt:
            self.event(m, "view", "paper", pid, view_time)
        note = self.rng.choice(NOTE_TEMPLATES) if self.rng.random() < 0.15 else None
        self.saves.append({"member": m, "paper_id": pid, "saved_at": when, "note": note})
        self.event(m, "save", "paper", pid, when)
        return True

    def generate_saves(self, target, members=None, topic=None, window=None):
        members = members or [m for m in self.members if m["kind"] == "regular"]
        weights = [m["activity"] for m in members]
        made, attempts = 0, 0
        while made < target and attempts < target * 20:
            attempts += 1
            m = self.wchoice(members, weights)
            t = topic or (self.rng.choice(m["interests"]) if self.rng.random() < 0.85
                          else self.rng.choice(sorted(self.pool)))
            pid = self.pick_paper(t)
            if pid in self.dup_of and self.rng.random() < 0.25:
                pid = self.dup_of[pid]  # some people save the duplicate record instead
            when = (self.clock.sample(after=max(m["created_at"], window[0]), until=window[1]) if window
                    else self.clock.sample(after=m["created_at"]))
            if self.add_save(m, pid, when, self.saved_set):
                made += 1
                if pid in self.bundle_of and not window:
                    for other in self.bundle_of[pid]:
                        if other != pid and self.rng.random() < 0.6:
                            later = self.clock.later(when, 6)
                            if self.add_save(m, other, later, self.saved_set):
                                made += 1
        return made

    def generate_unsaves(self):
        """About 3% of saves are later removed (the save and unsave events both stay in the log)."""
        kept = []
        for s in self.saves:
            later = self.clock.later(s["saved_at"], 24 * 14) if self.rng.random() < 0.03 else None
            if later:
                self.event(s["member"], "unsave", "paper", s["paper_id"], later)
            else:
                kept.append(s)
        self.saves = kept

    # ----- 6. posts, comments, upvotes --------------------------------------
    def make_post(self, m, topic, when):
        idx = self.rng.randrange(len(POST_TEMPLATES))
        title_t, body_t = POST_TEMPLATES[idx]
        paper = None
        if idx in PAPER_TEMPLATES or self.rng.random() < 0.15:
            paper = self.papers[self.pick_paper(topic)]
        kws = self.rng.sample(TOPIC_KEYWORDS[topic], 2)
        title = self.fill(title_t, topic, paper, kws)[:200]
        body = self.fill(body_t, topic, paper, kws)
        tags = [topic]
        if self.rng.random() < 0.3 and len(m["interests"]) > 1:
            tags.append(self.rng.choice([t for t in m["interests"] if t != topic]))
        links = []
        if self.rng.random() < 0.08:
            links.append((f"{topic} dataset", f"https://example.org/datasets/{topic}"))
        post = {"member": m, "topic": topic, "title": title, "content": body, "tags": tags, "created_at": when,
                "paper_id": paper["id"] if paper else None, "links": links,
                "popularity": self.rng.lognormvariate(0, 0.9) * (1.6 if m["role"] == "faculty" else 1.0),
                "comments": [], "upvoters": []}
        self.posts.append(post)
        return post

    def generate_posts(self, target, members=None, topic=None, window=None):
        members = members or [m for m in self.members if m["kind"] == "regular"]
        weights = [m["activity"] for m in members]
        made, attempts = 0, 0
        while made < target and attempts < target * 20:
            attempts += 1
            m = self.wchoice(members, weights)
            t = topic or (self.rng.choice(m["interests"]) if self.rng.random() < 0.9
                          else self.rng.choice(sorted(self.pool)))
            when = (self.clock.sample(after=max(m["created_at"], window[0]), until=window[1]) if window
                    else self.clock.sample(after=m["created_at"]))
            if when:
                self.make_post(m, t, when)
                made += 1
        return made

    def interested(self, topic, before):
        return [m for m in self.members if m["kind"] == "regular" and topic in m["interests"]
                and m["created_at"] < before]

    def generate_comments(self, target):
        posts = [p for p in self.posts if p["member"]["kind"] == "regular"]
        weights = [p["popularity"] for p in posts]
        regulars = [m for m in self.members if m["kind"] == "regular"]
        made, attempts = 0, 0
        while made < target and attempts < target * 30:
            attempts += 1
            post = self.wchoice(posts, weights)
            parent = None
            if post["comments"] and self.rng.random() < 0.35:
                parent = self.rng.choice(post["comments"])
                when = self.clock.later(parent["created_at"], 8)
            else:
                when = self.clock.later(post["created_at"], 30)
            if when is None:
                continue
            pool = self.interested(post["topic"], when) if self.rng.random() < 0.7 else []
            pool = pool or [m for m in regulars if m["created_at"] < when]
            pool = [m for m in pool if m is not (parent["member"] if parent else None)]
            if not pool:
                continue
            m = self.wchoice(pool, [x["activity"] + 0.1 for x in pool])
            if parent:
                text = self.rng.choice(REPLY_TEMPLATES).replace("{name}", parent["member"]["name"].split()[0])
                text = self.fill(text, post["topic"])
            else:
                text = self.fill(self.rng.choice(COMMENT_TEMPLATES), post["topic"])
            comment = {"member": m, "post": post, "parent": parent, "content": text, "created_at": when,
                       "upvoters": []}
            post["comments"].append(comment)
            self.comments.append(comment)
            self.event(m, "comment", "post", post, when)
            made += 1
        return made

    def generate_upvotes(self):
        for post in self.posts:
            if post["member"]["kind"] != "regular":
                continue
            n = self.nprng.poisson(post["popularity"] * 2.5)
            voters = [m for m in self.interested(post["topic"], self.clock.end_dt) if m is not post["member"]]
            for m in self.rng.sample(voters, min(n, len(voters))):
                when = self.clock.later(max(post["created_at"], m["created_at"]), 36)
                if when:
                    post["upvoters"].append((m, when))
                    self.event(m, "upvote", "post", post, when)
        for c in self.comments:
            if self.rng.random() < 0.25:
                voters = [m for m in self.interested(c["post"]["topic"], self.clock.end_dt) if m is not c["member"]]
                for m in self.rng.sample(voters, min(self.nprng.poisson(1.2), len(voters))):
                    when = self.clock.later(max(c["created_at"], m["created_at"]), 24)
                    if when:
                        c["upvoters"].append((m, when))
                        self.event(m, "upvote", "comment", c, when)

    # ----- 7. views and searches -------------------------------------------
    def search_query(self, topic):
        r = self.rng.random()
        if r < 0.35:
            q = topic_query(topic)
        elif r < 0.8:
            q = self.rng.choice(TOPIC_KEYWORDS[topic])
        else:
            words = re.findall(r"[A-Za-z][A-Za-z\-]+", self.papers[self.pick_paper(topic)]["title"])
            q = " ".join(words[:self.rng.randint(3, 5)])
        q = (q + self.rng.choice(SEARCH_SUFFIXES)).strip()
        return q.lower() if self.rng.random() < 0.7 else q

    def generate_searches(self, target, members=None, topic=None, window=None):
        members = members or [m for m in self.members if m["kind"] == "regular"]
        weights = [m["activity"] for m in members]
        made = 0
        for _ in range(target * 20):
            if made >= target:
                break
            m = self.wchoice(members, weights)
            t = topic or (self.rng.choice(m["interests"]) if self.rng.random() < 0.8
                          else self.rng.choice(sorted(self.pool)))
            when = (self.clock.sample(after=max(m["created_at"], window[0]), until=window[1]) if window
                    else self.clock.sample(after=m["created_at"]))
            if when:
                self.event(m, "search", query=self.search_query(t), when=when)
                made += 1
        return made

    def generate_views(self, target, members=None, topic=None, window=None):
        members = members or [m for m in self.members if m["kind"] == "regular"]
        weights = [m["activity"] for m in members]
        posts_by_topic = defaultdict(list)
        for p in self.posts:
            posts_by_topic[p["topic"]].append(p)
        made = 0
        for _ in range(target * 20):
            if made >= target:
                break
            m = self.wchoice(members, weights)
            t = topic or (self.rng.choice(m["interests"]) if self.rng.random() < 0.8
                          else self.rng.choice(sorted(self.pool)))
            r = self.rng.random()
            if r < 0.55 or topic:
                when = (self.clock.sample(after=max(m["created_at"], window[0]), until=window[1]) if window
                        else self.clock.sample(after=m["created_at"]))
                if when:
                    self.event(m, "view", "paper", self.pick_paper(t), when)
                    made += 1
            elif r < 0.9 and posts_by_topic[t]:
                post = self.rng.choice(posts_by_topic[t])
                when = self.clock.later(max(post["created_at"], m["created_at"]), 72)
                if when:
                    self.event(m, "view", "post", post, when)
                    made += 1
            else:
                others = [o for o in self.members if o is not m and (o["department"] == m["department"]
                                                                     or set(o["interests"]) & set(m["interests"]))]
                when = self.clock.sample(after=m["created_at"])
                if others and when:
                    self.event(m, "view", "user", self.rng.choice(others), when)
                    made += 1
        return made

    # ----- 8. planted topic spikes -----------------------------------------
    def plant_spikes(self):
        spikes = []
        for topic, start in self.cfg.spikes:
            if topic not in self.pool:
                continue
            start_dt = datetime.combine(date.fromisoformat(start), time(0, 0))
            end_dt = start_dt + timedelta(days=self.cfg.spike_days) - timedelta(minutes=1)
            window = (start_dt, end_dt)
            members = [m for m in self.interested(topic, start_dt)] or None
            injected = {
                "posts": self.generate_posts(self.cfg.spike_posts, members, topic, window),
                "searches": self.generate_searches(self.cfg.spike_searches, None, topic, window),
                "views": self.generate_views(self.cfg.spike_views, None, topic, window),
                "saves": self.generate_saves(self.cfg.spike_saves, None, topic, window),
            }
            spikes.append({"topic": topic, "start": start_dt.isoformat(), "end": end_dt.isoformat(),
                           "injected": injected})
        self.gt["topic_spikes"] = spikes

    # ----- 9. planted spam accounts and scraper bot -------------------------
    def plant_spam(self):
        cfg, accounts = self.cfg, []
        regular_posts = [p for p in self.posts if p["member"]["kind"] == "regular"]
        targets = [m for m in self.members if m["kind"] == "regular"]
        popular_topics = sorted(self.pool)
        for i in range(cfg.spam_promo + cfg.spam_subtle):
            promo = i < cfg.spam_promo
            name = (self.rng.choice(["Quick Thesis Help", "Easy Earnings Official", "Paper Publish Fast",
                                     "Assignment Experts India", "Scopus Guaranteed"]) + f" {i + 1}"
                    if promo else self.unique_name(self.used_names))
            created = (self.clock.sample(after=self.clock.start_dt + timedelta(days=20),
                                         until=self.clock.end_dt - timedelta(days=25))
                       or self.clock.start_dt + timedelta(days=30))
            topics = self.rng.sample(popular_topics, 2)
            m = self.make_member(name, self.rng.choice(list(DEPARTMENT_TOPICS)), "student", created, topics, 0.0,
                                 kind="promo_spam" if promo else "subtle_spam")
            link = f"https://{'quick-thesis-help' if promo else 'study-resources'}{i}.example/offer"
            burst_end = created + timedelta(days=2 if promo else 21)
            n_posts = self.rng.randint(12, 20) if promo else self.rng.randint(6, 9)
            n_comments = self.rng.randint(20, 35) if promo else self.rng.randint(8, 12)
            n_follows = self.rng.randint(40, 55) if promo else self.rng.randint(10, 15)
            for _ in range(n_posts):
                when = created + (burst_end - created) * self.rng.random()
                t = self.rng.choice(topics)
                text = (self.rng.choice(PROMO_TEMPLATES) if promo else self.rng.choice(SUBTLE_TEMPLATES))
                text = self.fill(text.replace("{link}", link), t)
                post = {"member": m, "topic": t, "title": text[:80], "content": text, "tags": [t],
                        "created_at": when, "paper_id": None, "links": [("offer", link)], "popularity": 0.1,
                        "comments": [], "upvoters": []}
                self.posts.append(post)
                self.event(m, "post", "post", post, when)
            for _ in range(n_comments):
                when = created + (burst_end - created) * self.rng.random()
                older = [p for p in regular_posts if p["created_at"] < when]
                if not older:
                    continue
                post = self.rng.choice(older)
                text = self.fill((self.rng.choice(PROMO_TEMPLATES) if promo
                                  else self.rng.choice(SUBTLE_TEMPLATES)).replace("{link}", link), post["topic"])
                c = {"member": m, "post": post, "parent": None, "content": text, "created_at": when, "upvoters": []}
                post["comments"].append(c)
                self.comments.append(c)
                self.event(m, "comment", "post", post, when)
            for o in self.rng.sample(targets, min(n_follows, len(targets))):
                when = created + timedelta(minutes=self.rng.randint(1, 600 if promo else 20000))
                if when > max(created, o["created_at"]) and when <= self.clock.end_dt:
                    self.follows.append((m, o, when))
                    self.event(m, "follow", "user", o, when)
            accounts.append({"email": m["email"], "kind": m["kind"], "member": m})
        for i in range(cfg.scraper_bots):
            dept = self.rng.choice(list(DEPARTMENT_TOPICS))
            m = self.make_member(self.unique_name(self.used_names), dept, "student",
                                 self.clock.start_dt - timedelta(days=30),
                                 self.rng.sample([t[0] for t in DEPARTMENT_TOPICS[dept]], 2), 0.3, kind="scraper_bot")
            day = (self.clock.sample(after=self.clock.start_dt + timedelta(days=60))
                   or self.clock.start_dt + timedelta(days=90))
            burst = datetime.combine(day.date(), time(2, 0))  # 2 a.m. burst
            all_papers = sorted(self.papers)
            for k in range(1500):
                self.event(m, "view", "paper", all_papers[k % len(all_papers)], burst + timedelta(seconds=5 * k))
            for k in range(250):
                self.event(m, "search", query=self.search_query(self.rng.choice(popular_topics)),
                           when=burst + timedelta(seconds=30 * k + 2))
            accounts.append({"email": m["email"], "kind": "scraper_bot", "member": m,
                             "burst_start": burst.isoformat()})
        self.spam_accounts = accounts

    # ----- 10. write everything to the database -----------------------------
    def write(self):
        # Users, in the order they joined.
        tag_cache = {}

        def tags_for(names):
            missing = [n for n in names if n not in tag_cache]
            for t in get_or_create_tags(missing):
                tag_cache[t.name] = t
            return [tag_cache[n] for n in names]

        for m in sorted(self.members, key=lambda x: x["created_at"]):
            u = User(name=m["name"], email=m["email"], password=self.password_hash, role=m["role"],
                     department=m["department"], research_interests=m["research_interests"], bio=m["bio"],
                     created_at=m["created_at"], active=True)
            u.tags = tags_for(m["interests"])
            db.session.add(u)
            m["obj"] = u
        db.session.flush()
        uid = lambda m: m["obj"].id  # noqa: E731

        # Follows
        if self.follows:
            db.session.execute(FollowUser.__table__.insert(), [
                {"follower_id": uid(a), "followed_id": uid(b), "created_at": w} for a, b, w in self.follows])
        if self.topic_follows:
            db.session.execute(FollowTag.__table__.insert(), [
                {"user_id": uid(m), "tag_id": tags_for([t])[0].id, "created_at": w} for m, t, w in self.topic_follows])

        # Saves, then collections built from them
        db.session.execute(SavedPaper.__table__.insert(), [
            {"user_id": uid(s["member"]), "paper_id": s["paper_id"], "saved_at": s["saved_at"], "note": s["note"]}
            for s in sorted(self.saves, key=lambda s: s["saved_at"])])
        saved_ids = {(u, p): i for i, u, p in db.session.query(SavedPaper.id, SavedPaper.user_id, SavedPaper.paper_id)}
        by_member = defaultdict(list)
        for s in self.saves:
            by_member[id(s["member"])].append(s)
        n_collections = 0
        for m in self.members:
            items = by_member.get(id(m), [])
            if m["kind"] != "regular" or len(items) < 4 or self.rng.random() > 0.45:
                continue
            for topic in m["interests"][:self.rng.randint(1, 2)]:
                chosen = [s for s in items if self.papers[s["paper_id"]]["topic"] == topic]
                if len(chosen) < 2:
                    continue
                name = self.rng.choice(["Reading list", "Thesis references", "To read", "Key papers"]) + \
                    f": {topic.replace('-', ' ')}"
                created = min(s["saved_at"] for s in chosen)
                col = Collection(user_id=uid(m), name=name, created_at=created)
                col.items = [CollectionItem(saved_paper_id=saved_ids[(uid(m), s["paper_id"])], added_at=s["saved_at"])
                             for s in chosen]
                db.session.add(col)
                n_collections += 1

        # Posts (ordered by time, so IDs increase with time like in a real system)
        for p in sorted(self.posts, key=lambda p: p["created_at"]):
            post = Post(user_id=uid(p["member"]), title=p["title"], content=p["content"], tag=p["tags"][0],
                        created_at=p["created_at"], updated_at=p["created_at"], upvote_count=len(p["upvoters"]))
            post.tags = tags_for(p["tags"])
            if p["paper_id"]:
                post.attachments.append(PostAttachment(paper_id=p["paper_id"],
                                                       label=self.papers[p["paper_id"]]["title"][:300]))
            for label, url in p["links"]:
                post.attachments.append(PostAttachment(url=url, label=label))
            db.session.add(post)
            p["obj"] = post
        db.session.flush()

        # Comments (parents always earlier than replies)
        for c in sorted(self.comments, key=lambda c: c["created_at"]):
            obj = Comment(post_id=c["post"]["obj"].id, user_id=uid(c["member"]), content=c["content"],
                          created_at=c["created_at"], upvote_count=len(c["upvoters"]),
                          parent=c["parent"]["obj"] if c["parent"] else None)
            db.session.add(obj)
            c["obj"] = obj
        db.session.flush()

        # Upvotes
        rows = [{"user_id": uid(m), "target_type": "post", "target_id": p["obj"].id, "created_at": w}
                for p in self.posts for m, w in p["upvoters"]]
        rows += [{"user_id": uid(m), "target_type": "comment", "target_id": c["obj"].id, "created_at": w}
                 for c in self.comments for m, w in c["upvoters"]]
        if rows:
            db.session.execute(Upvote.__table__.insert(), rows)

        # Activity events: post events for regular posts are added here (spam ones were added already).
        for p in self.posts:
            if p["member"]["kind"] == "regular":
                self.event(p["member"], "post", "post", p, p["created_at"])
        event_rows = []
        for e in sorted(self.events, key=lambda e: e["created_at"]):
            target = e["target_id"]
            if e["target_type"] in ("post", "comment") and isinstance(target, dict):
                target = target["obj"].id
            elif e["target_type"] == "user" and isinstance(target, dict):
                target = uid(target)
            elif e["target_type"] == "tag" and isinstance(target, str):
                target = tags_for([target])[0].id
            event_rows.append({"user_id": uid(e["user"]), "event_type": e["event_type"],
                               "target_type": e["target_type"], "target_id": target,
                               "query_text": e["query_text"], "created_at": e["created_at"]})
        for i in range(0, len(event_rows), 5000):
            db.session.execute(ActivityEvent.__table__.insert(), event_rows[i:i + 5000])
        db.session.commit()
        self.n_collections = n_collections
        return event_rows

    # ----- run everything ---------------------------------------------------
    def run(self):
        cfg = self.cfg
        self.saves, self.posts, self.comments = [], [], []
        self.saved_set, self.dup_of = set(), {}
        self.log("Generating synthetic university activity (seed=%d)..." % cfg.seed)
        self.load_corpus()
        self.generate_members()
        self.plant_duplicates()
        self.generate_follows()
        self.plant_bundles()
        self.generate_saves(cfg.saves)
        self.generate_posts(cfg.posts)
        self.plant_spikes()             # before comments, so spike posts also get discussed
        self.generate_comments(cfg.comments)
        self.generate_upvotes()
        pre_views = sum(1 for e in self.events if e["event_type"] == "view")
        self.generate_views(max(cfg.views - pre_views, 0))
        self.generate_searches(cfg.searches)
        self.generate_unsaves()
        self.plant_spam()
        event_rows = self.write()

        self.gt["spam_accounts"] = [{"user_id": a["member"]["obj"].id, "email": a["email"], "kind": a["kind"],
                                     **({"burst_start": a["burst_start"]} if "burst_start" in a else {})}
                                    for a in self.spam_accounts]
        self.gt["newcomers"] = [m["obj"].id for m in self.members if m["kind"] == "newcomer"]
        for b in self.gt["co_save_bundles"]:
            b["paper_ids"] = [int(x) for x in b["paper_ids"]]
        summary = self.summary(event_rows)
        self.gt["summary"] = summary
        return summary, self.gt

    def summary(self, event_rows):
        kinds = Counter(m["kind"] for m in self.members)
        ev = Counter(e["event_type"] for e in event_rows)
        spam_ids = {m["obj"].id for m in self.members if m["kind"] not in ("regular", "newcomer")}
        ev_clean = Counter(e["event_type"] for e in event_rows if e["user_id"] not in spam_ids)
        return {
            "members_total": len(self.members), "members_by_kind": dict(kinds),
            "departments": len({m["department"] for m in self.members}),
            "posts": len(self.posts), "comments": len(self.comments),
            "replies": sum(1 for c in self.comments if c["parent"]),
            "posts_plus_comments": len(self.posts) + len(self.comments),
            "saves_kept": len(self.saves), "collections": self.n_collections,
            "follows_user": len(self.follows), "follows_topic": len(self.topic_follows),
            "upvotes": sum(len(p["upvoters"]) for p in self.posts) + sum(len(c["upvoters"]) for c in self.comments),
            "events_by_type": dict(ev),
            "save_view_search_events": ev["save"] + ev["view"] + ev["search"],
            "save_view_search_events_excluding_spam": ev_clean["save"] + ev_clean["view"] + ev_clean["search"],
            "first_event": min(e["created_at"] for e in event_rows).isoformat(),
            "last_event": max(e["created_at"] for e in event_rows).isoformat(),
            "duplicates": len(self.gt["duplicates"]),
            "author_variants": sum(v["changed"] for v in self.gt["author_variants"]),
            "spam_accounts": len(self.spam_accounts), "topic_spikes": len(self.gt["topic_spikes"]),
        }


# ---------------------------------------------------------------------------
# Perturbation helpers (planted duplicates and author variants)
# ---------------------------------------------------------------------------
SPELLING = [("ization", "isation"), ("yze", "yse"), ("behavior", "behaviour"), ("modeling", "modelling"),
            ("center", "centre")]


def perturb_title(title, rng):
    """Apply 1-2 realistic changes. Returns (new_title, list_of_changes)."""
    ops = ["lowercase", "punctuation", "typo", "subtitle", "spelling", "ampersand", "suffix"]
    rng.shuffle(ops)
    new, changes = title, []
    for op in ops:
        if len(changes) >= rng.randint(1, 2):
            break
        before = new
        if op == "lowercase":
            new = new.lower()
        elif op == "punctuation":
            new = re.sub(r"[:;,\-–—()?']", " ", new)
            new = re.sub(r"\s+", " ", new).strip()
        elif op == "typo":
            words = [i for i, w in enumerate(new.split()) if len(w) > 5 and w.isalpha()]
            if words:
                parts = new.split()
                i = rng.choice(words)
                w = parts[i]
                j = rng.randrange(1, len(w) - 2)
                parts[i] = w[:j] + w[j + 1] + w[j] + w[j + 2:]
                new = " ".join(parts)
        elif op == "subtitle" and ":" in new and len(new.split(":")[0]) > 15:
            new = new.split(":")[0].strip()
        elif op == "spelling":
            for a, b in SPELLING:
                if a in new:
                    new = new.replace(a, b)
                    break
        elif op == "ampersand" and " and " in new:
            new = new.replace(" and ", " & ", 1)
        elif op == "suffix":
            new = new + rng.choice([" (Preprint)", " [Extended Version]", "."])
        if new != before:
            changes.append(op)
    if new == title:
        new, changes = title.lower() + " (preprint)", ["lowercase", "suffix"]
    return new[:300], changes


def author_variant(name, rng):
    """'Yann LeCun' -> one of 'Y. LeCun', 'LeCun, Yann', 'Y LeCun', 'Yann Le Cun'...; may return the same name."""
    parts = name.split()
    if len(parts) < 2 or rng.random() < 0.2:
        return name
    first, last, middle = parts[0], parts[-1], parts[1:-1]
    options = [f"{first[0]}. {last}", f"{last}, {first}", f"{first[0]} {last}",
               f"{first[0]}. {' '.join(m[0] + '.' for m in middle)} {last}".replace("  ", " ")]
    if middle:
        options.append(f"{first} {last}")                       # drop middle name
    if re.search(r"[a-z][A-Z]", last):
        options.append(f"{first} {re.sub(r'([a-z])([A-Z])', r'\1 \2', last)}")  # LeCun -> Le Cun
    return rng.choice(options)


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    return obj


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def synthetic_exists():
    return User.query.filter(User.email.like(f"%@{SYNTHETIC_DOMAIN}")).first() is not None


DEMO_ADMIN_EMAIL = f"admin@{SYNTHETIC_DOMAIN}"


def ensure_demo_admin(password):
    """Create the demo administrator (same password as the synthetic members). Uses no randomness, so the
    generated data and ground truth are unaffected; clear_synthetic() removes it with the other demo accounts."""
    user = User.query.filter_by(email=DEMO_ADMIN_EMAIL).first()
    if user is None:
        user = User(name="Platform Admin", email=DEMO_ADMIN_EMAIL, role="admin", department=next(iter(DEPARTMENT_TOPICS)),
                    research_interests="Platform administration and research analytics")
        db.session.add(user)
    user.role = "admin"
    user.set_password(password)
    db.session.commit()
    return user


def clear_synthetic():
    """Remove all generated members, their activity and the planted duplicate papers."""
    user_ids = [u for (u,) in db.session.query(User.id).filter(User.email.like(f"%@{SYNTHETIC_DOMAIN}"))]
    dup_ids = [p for (p,) in db.session.query(PaperSource.paper_id).filter(PaperSource.source == DUPLICATE_SOURCE)]
    if user_ids:
        post_ids = [p for (p,) in db.session.query(Post.id).filter(Post.user_id.in_(user_ids))]
        comment_ids = [c for (c,) in db.session.query(Comment.id).filter(
            (Comment.user_id.in_(user_ids)) | (Comment.post_id.in_(post_ids or [-1])))]
        db.session.query(ActivityEvent).filter(ActivityEvent.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.session.query(Upvote).filter((Upvote.user_id.in_(user_ids)) |
                                        ((Upvote.target_type == "post") & Upvote.target_id.in_(post_ids or [-1])) |
                                        ((Upvote.target_type == "comment") & Upvote.target_id.in_(comment_ids or [-1]))
                                        ).delete(synchronize_session=False)
        if comment_ids:
            db.session.query(Comment).filter(Comment.id.in_(comment_ids), Comment.parent_id.isnot(None)).delete(
                synchronize_session=False)
            db.session.query(Comment).filter(Comment.id.in_(comment_ids)).delete(synchronize_session=False)
        if post_ids:
            db.session.execute(post_tags.delete().where(post_tags.c.post_id.in_(post_ids)))
            db.session.query(PostAttachment).filter(PostAttachment.post_id.in_(post_ids)).delete(synchronize_session=False)
            db.session.query(Post).filter(Post.id.in_(post_ids)).delete(synchronize_session=False)
        saved = [s for (s,) in db.session.query(SavedPaper.id).filter(SavedPaper.user_id.in_(user_ids))]
        if saved:
            db.session.query(CollectionItem).filter(CollectionItem.saved_paper_id.in_(saved)).delete(synchronize_session=False)
        db.session.query(Collection).filter(Collection.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.session.query(SavedPaper).filter(SavedPaper.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.session.query(FollowUser).filter((FollowUser.follower_id.in_(user_ids)) |
                                            (FollowUser.followed_id.in_(user_ids))).delete(synchronize_session=False)
        db.session.query(FollowTag).filter(FollowTag.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.session.execute(user_tags.delete().where(user_tags.c.user_id.in_(user_ids)))
        # F7/F8 rows that point at these members (flags they received or reviewed, assistant questions)
        db.session.query(SpamFlag).filter((SpamFlag.user_id.in_(user_ids)) |
                                          (SpamFlag.reviewed_by_id.in_(user_ids))).delete(synchronize_session=False)
        db.session.query(AssistantQuery).filter(AssistantQuery.user_id.in_(user_ids)).delete(synchronize_session=False)
        db.session.query(User).filter(User.id.in_(user_ids)).delete(synchronize_session=False)
    if dup_ids:
        db.session.query(SavedPaper).filter(SavedPaper.paper_id.in_(dup_ids)).delete(synchronize_session=False)
        db.session.query(PostAttachment).filter(PostAttachment.paper_id.in_(dup_ids)).delete(synchronize_session=False)
        db.session.query(PaperAuthor).filter(PaperAuthor.paper_id.in_(dup_ids)).delete(synchronize_session=False)
        db.session.query(PaperSource).filter(PaperSource.paper_id.in_(dup_ids)).delete(synchronize_session=False)
        db.session.execute(paper_tags.delete().where(paper_tags.c.paper_id.in_(dup_ids)))
        db.session.query(Paper).filter(Paper.id.in_(dup_ids)).delete(synchronize_session=False)
    db.session.commit()
    return len(user_ids), len(dup_ids)


def generate(cfg=None, password="", ground_truth_path=None, log=print):
    """Generate everything. Returns (summary, ground_truth). Writes the ground truth JSON if a path is given."""
    cfg = cfg or SynthConfig()
    if synthetic_exists():
        raise RuntimeError("Synthetic data already exists. Use --replace to regenerate it.")
    summary, gt = Generator(cfg, password, log).run()
    if ground_truth_path:
        os.makedirs(os.path.dirname(ground_truth_path), exist_ok=True)
        gt = {"_note": "Ground-truth labels for evaluation ONLY. The application never reads this file.",
              "generated_at": datetime.now().isoformat(timespec="seconds"), **gt}
        with open(ground_truth_path, "w", encoding="utf-8") as fh:
            json.dump(_jsonable(gt), fh, indent=2, ensure_ascii=False)
    return summary, gt
