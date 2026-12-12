"""F8 Research assistant page: ask a question, get an answer with citations and the supporting passages."""
from flask import Blueprint, flash, render_template, request
from flask_login import current_user, login_required

from models import AssistantQuery, SavedPaper
from modules import assistant
from modules.activity import log_event
from modules.utils import clean_text

bp = Blueprint("assistant", __name__)
SCOPES = {"all": "All papers and articles", "library": "Chanakya library (saved by members)",
          "mine": "My library only"}
EXAMPLES = ["How does molecular docking help in virtual screening of drug candidates?",
            "How can UPI improve financial inclusion in rural India?",
            "What are the challenges of regulating artificial intelligence?",
            "How do recommender systems handle the cold start problem?"]


@bp.route("/assistant", methods=["GET", "POST"])
@login_required
def ask():
    answer = None
    question = clean_text(request.values.get("q"), 500)
    scope = request.values.get("scope", "all")
    scope = scope if scope in SCOPES else "all"
    if request.method == "POST":
        if len(question) < 5:
            flash("Please type a question (at least a few words).", "error")
        else:
            answer = assistant.answer_question(question, scope, current_user)
            log_event(current_user.id, "ask", query_text=question,
                      extra={"scope": scope, "mode": answer.mode, "cited": list(answer.citations)})
    history = (AssistantQuery.query.filter_by(user_id=current_user.id)
               .order_by(AssistantQuery.created_at.desc()).limit(8).all())
    saved_count = SavedPaper.query.filter_by(user_id=current_user.id).count()
    return render_template("assistant.html", answer=answer, question=question, scope=scope, scopes=SCOPES,
                           examples=EXAMPLES, history=history, saved_count=saved_count,
                           highlight=assistant.highlight, render_answer=assistant.render_answer)
