"""Deterministic inputs for generated checks. Each suite records its own results."""
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st

PROPS = settings(
    max_examples=200,
    deadline=None,
    database=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)

# Common CJK characters with no bracket, quote, colon or label word in them.
CJK = "今天我们你他好吃饭去看电影明后周末还是要不睡觉了买点水果猫狗书车站雨晴冷热路远近家玩想做"
cjk_text = st.text(alphabet=CJK, min_size=1, max_size=20)

JSONISH = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(10**400), max_value=10**400),
        st.floats(allow_nan=True, allow_infinity=True),
        st.text(max_size=6),
    ),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner, max_size=3),
    max_leaves=8,
)


def property_result(prop) -> tuple[bool, str]:
    """Keep the counterexample with the check in the domain suite."""
    try:
        prop()
    except Exception as exc:
        notes = " | ".join(getattr(exc, "__notes__", []))
        return False, f"{type(exc).__name__}: {str(exc)[:300]} {notes[:600]}"
    return True, ""
