"""F6 'For you' page: papers, people and discussions recommended to the member, each with a reason."""
from flask import Blueprint, render_template
from flask_login import current_user, login_required

from models import SavedPaper
from modules.recommendations import recommend_papers_for, recommend_people_for, recommend_posts_for

bp = Blueprint("recommend", __name__)


@bp.route("/for-you")
@login_required
def for_you():
    cold_start = SavedPaper.query.filter_by(user_id=current_user.id).count() == 0
    return render_template("recommendations.html", papers=recommend_papers_for(current_user, 10),
                           people=recommend_people_for(current_user, 6), posts=recommend_posts_for(current_user, 6),
                           cold_start=cold_start)
