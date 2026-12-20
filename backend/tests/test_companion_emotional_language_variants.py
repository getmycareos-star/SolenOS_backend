"""Natural-language variants that must activate the correct Companion response contract."""
import pytest

from app.api.collaboration import _caregiver_interaction_guidance


@pytest.mark.parametrize(
    "message,required_guidance",
    [
        ("I miss Mum.", "GRIEF RESPONSE"),
        ("I miss my mother.", "GRIEF RESPONSE"),
        ("I miss Dad and how he used to be.", "GRIEF RESPONSE"),
        ("I am mourning who she used to be.", "GRIEF RESPONSE"),
        ("I feel grief over how dementia changed my father.", "GRIEF RESPONSE"),
        ("I feel like a terrible daughter.", "SELF-BLAME RESPONSE"),
        ("I'm not doing enough for my mother.", "SELF-BLAME RESPONSE"),
        ("I can't forgive myself for losing my temper.", "SELF-BLAME RESPONSE"),
        ("I have no support at home.", "LONELINESS RESPONSE"),
        ("Nobody around me understands.", "LONELINESS RESPONSE"),
        ("No one is helping me with Dad.", "LONELINESS RESPONSE"),
        ("I feel unsupported.", "LONELINESS RESPONSE"),
        ("Dad had a good day today.", "POSITIVE MOMENT RESPONSE"),
        ("Mum smiled at lunch.", "POSITIVE MOMENT RESPONSE"),
        ("Dad enjoyed breakfast with me.", "POSITIVE MOMENT RESPONSE"),
        ("I'm angry at my sister about the care arrangements.", "ANGER RESPONSE"),
        ("I'm frustrated with this whole situation.", "ANGER RESPONSE"),
        ("I'm frustrated with this whole situation.", "DISTRESS RESPONSE"),
        ("I'm heartbroken today.", "DISTRESS RESPONSE"),
        ("I feel low today.", "DISTRESS RESPONSE"),
    ],
    ids=[
        "grief_miss_mum", "grief_miss_mother", "grief_miss_dad", "grief_mourning_identity",
        "grief_changed_relationship", "guilt_terrible_daughter", "guilt_not_enough",
        "guilt_cannot_forgive", "loneliness_no_support", "loneliness_not_understood",
        "loneliness_no_help", "loneliness_unsupported", "positive_good_day",
        "positive_smile", "positive_enjoyed_breakfast", "anger_family_member",
        "anger_situation", "distress_frustration", "distress_heartbroken", "distress_low",
    ],
)
def test_emotional_language_variants_activate_specific_response_guidance(message, required_guidance):
    guidance = _caregiver_interaction_guidance(message)
    assert required_guidance in guidance, {"message": message, "guidance": guidance}
