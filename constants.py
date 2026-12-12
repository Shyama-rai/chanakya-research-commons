"""Fixed lists used across the app (roles, departments, limits)."""

# Roles a person may choose when registering. 'admin' is NOT self-selectable:
# admins are created with `python database/db_setup.py create-admin`.
ROLES = ["student", "faculty", "researcher", "admin"]
SELF_REGISTER_ROLES = ["student", "faculty", "researcher"]

DEPARTMENTS = [
    "Computer Science and Engineering",
    "Artificial Intelligence and Data Science",
    "Electronics and Communication Engineering",
    "Mechanical Engineering",
    "Biotechnology",
    "Economics",
    "Management",
    "Law",
]

MAX_TAGS = 10
MAX_TAG_LENGTH = 50
POSTS_PER_PAGE = 15
