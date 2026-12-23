"""Store revocable browser sessions without storing login bearers."""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_context().config.attributes["database"]
    db.browser_logins.create(op.get_bind(), checkfirst=True)


def downgrade():
    db = op.get_context().config.attributes["database"]
    db.browser_logins.drop(op.get_bind(), checkfirst=True)
