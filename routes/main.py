"""Home page."""
from flask import Blueprint, render_template
from sqlalchemy import func

from models import Paper, Post, SavedPaper, User, db

bp = Blueprint("main", __name__)


@bp.route("/")
def home():
    stats = {
        "members": db.session.query(func.count(User.id)).scalar(),
        "posts": db.session.query(func.count(Post.id)).scalar(),
        "papers": db.session.query(func.count(Paper.id)).scalar(),
        "library": db.session.query(func.count(func.distinct(SavedPaper.paper_id))).scalar(),
    }
    return render_template("index.html", stats=stats)
