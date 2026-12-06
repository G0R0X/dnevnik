from types import SimpleNamespace

from db.crud.main import selection_ready


def make_group(group_id, slot, selectable=True):
    return SimpleNamespace(id=group_id, slot=slot, selectable=selectable)


def test_class_without_choice_groups_is_ready():
    assert selection_ready([make_group("common", None)], [])


def test_slot_requires_a_choice():
    groups = [
        make_group("english-1", "english"),
        make_group("english-2", "english"),
        make_group("common", None),
    ]
    assert not selection_ready(groups, [])
    assert selection_ready(groups, ["english-1"])
    assert selection_ready(groups, ["english-2"])


def test_every_slot_needs_a_choice():
    groups = [
        make_group("english-1", "english"),
        make_group("profile-1", "profile"),
        make_group("profile-2", "profile"),
    ]
    assert not selection_ready(groups, ["english-1"])
    assert selection_ready(groups, ["english-1", "profile-1"])


def test_selected_group_of_another_slot_does_not_help():
    groups = [
        make_group("english-1", "english"),
        make_group("profile-1", "profile"),
    ]
    assert not selection_ready(groups, ["profile-1"])


def test_closed_group_is_not_required_and_not_counted():
    groups = [
        make_group("english-1", "english", selectable=False),
        make_group("english-2", "english"),
    ]
    assert not selection_ready(groups, [])
    assert selection_ready(groups, ["english-2"])
    # выбранная закрытая группа не закрывает слот
    assert not selection_ready(groups, ["english-1"])


def test_slot_with_only_closed_groups_is_skipped():
    groups = [
        make_group("english-1", "english", selectable=False),
        make_group("profile-1", "profile"),
    ]
    assert not selection_ready(groups, [])
    assert selection_ready(groups, ["profile-1"])
