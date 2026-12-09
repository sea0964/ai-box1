from inspect import signature
from linebot.v3.messaging import IssueLinkTokenResponse, MessagingApi
from sqlalchemy import CheckConstraint
from app.models import LineAccountLinkIntent

def test_pinned_sdk_exposes_the_reviewed_issue_link_token_contract() -> None:
    assert callable(MessagingApi.issue_link_token)
    parameters = signature(MessagingApi.issue_link_token).parameters
    assert tuple(parameters)[:2] == ('self', 'user_id')
    assert IssueLinkTokenResponse.__fields__['link_token'].alias == 'linkToken'

def test_direct_link_consumed_intent_has_a_sessionless_schema_state() -> None:
    checks = {constraint.name: str(constraint.sqltext) for constraint in LineAccountLinkIntent.__table__.constraints if isinstance(constraint, CheckConstraint)}
    assert 'DIRECT_CONSUMED' in checks['ck_line_link_intents_state']
    assert "state = 'DIRECT_CONSUMED'" in checks['ck_line_link_intents_state_shape']
