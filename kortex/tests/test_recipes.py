"""Finding and saving recipes."""

from tools.recipes import RECIPES_DIR, Recipe, load_recipes, parse_recipe, recipe_toolset, search


def recipe(name: str, title: str, keywords: tuple[str, ...], body: str = "") -> Recipe:
    return Recipe(name, title, keywords, body)


def test_front_matter_is_parsed():
    parsed = parse_recipe("x", "---\ntitle: Do a thing\nkeywords: one, two words\n---\nThe body.\n")

    assert parsed == Recipe("x", "Do a thing", ("one", "two words"), "The body.\n")
    assert parse_recipe("y", "Just text.") == Recipe("y", "y", (), "Just text.")


def test_title_and_keyword_words_rank_first_and_at_most_two_return():
    recipes = [
        recipe("a", "Change Konsole's font", ("konsole", "terminal"), "kwriteconfig6 ..."),
        recipe("b", "Change Dolphin's settings", ("dolphin", "hidden files"), "konsole is unrelated"),
        recipe("c", "Dolphin hidden files", ("dolphin",), ""),
        recipe("d", "Dolphin tabs", ("dolphin",), ""),
    ]

    assert [r.name for r in search(recipes, "show hidden files in dolphin")] == ["b", "c"]


def test_a_body_or_stop_word_match_alone_returns_nothing():
    recipes = [recipe("a", "Change the font in Konsole", ("konsole",), "Also works for dolphin.")]

    assert search(recipes, "dolphin") == []
    assert search(recipes, "how to change the") != []  # "change" is a real word
    assert search(recipes, "how to do it in the") == []


def test_the_shipped_recipes_are_found():
    names = [r.name for r in search(load_recipes(RECIPES_DIR), "dolphin hidden files")]

    assert names[0] == "dolphin-settings"


def test_a_saved_recipe_is_found_and_never_overwritten(tmp_path):
    tools = recipe_toolset(tmp_path).tools
    save, find = tools["save_recipe"].function, tools["find_recipe"].function

    assert save("Show the tab bar in Dolphin", ["dolphin", "tabs"], "kwriteconfig6 ...") == \
        "Saved recipes/show-the-tab-bar-in-dolphin.md."
    assert "already exists" in save("Show the tab bar in Dolphin!", ["x"], "other")

    assert find("dolphin tab bar").startswith("# Show the tab bar in Dolphin\nkwriteconfig6 ...")
    assert find("spotify").startswith("No recipe matches.")
    assert tools["save_recipe"].requires_approval
