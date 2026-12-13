"""Recipes: short how-to notes the model looks up (PRD FR-7.7).

Each is a Markdown file in kortex/recipes/ with `title` and `keywords` front
matter. They say how to do something on this machine; they grant no permission,
since every command still goes through run_command's policy. They cost tokens
only when find_recipe returns them.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import Field
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset

from daemon.config import KORTEX_DIR

RECIPES_DIR = KORTEX_DIR / "recipes"
MAX_RESULTS = 2
MAX_CHARS = 1500
WORD = re.compile(r"[a-z0-9]+")
STOP_WORDS = frozenset(
    "a an and by can do for from how i in is it me my of on or set the to turn up what with".split()
)


@dataclass(frozen=True)
class Recipe:
    name: str  # file name without .md
    title: str
    keywords: tuple[str, ...]
    body: str

    def as_markdown(self) -> str:
        return f"---\ntitle: {self.title}\nkeywords: {', '.join(self.keywords)}\n---\n{self.body.strip()}\n"


def recipe_toolset(directory: Path = RECIPES_DIR) -> FunctionToolset:
    def find_recipe(query: str) -> str:
        """Look up how to do something on this machine before using run_command.

        Args:
            query: a few words naming the app and the task, e.g. "dolphin hidden files".
        """
        found = search(load_recipes(directory), query)
        if not found:
            return "No recipe matches. Work it out, carefully, with read-only commands first."
        return "\n\n".join(f"# {r.title}\n{shorten(r.body.strip())}" for r in found)

    def save_recipe(
        title: str,
        keywords: Annotated[list[str], Field(min_length=1, max_length=12)],
        body: Annotated[str, Field(max_length=MAX_CHARS)],
    ) -> str:
        """Save a recipe for next time. Only after the user agreed to save one; they see the
        full text and approve it.

        Args:
            title: what it does, e.g. "Show hidden files in Dolphin by default".
            keywords: words someone might use when asking for it.
            body: the commands, the gotchas, and how to check it worked. Markdown, brief.
        """
        name = slug(title)
        if not name:
            return "The title needs some letters or digits."
        path = directory / f"{name}.md"
        if path.exists():
            return f"A recipe named {name} already exists; nothing saved."
        path.write_text(Recipe(name, title.strip(), tuple(k.strip() for k in keywords), body).as_markdown())
        return f"Saved recipes/{name}.md."

    return FunctionToolset([Tool(find_recipe), Tool(save_recipe, requires_approval=True)])


def load_recipes(directory: Path) -> list[Recipe]:
    """Read on each lookup, so a saved or edited recipe counts at once. There are few."""
    return [parse_recipe(path.stem, path.read_text()) for path in sorted(directory.glob("*.md"))]


def parse_recipe(name: str, text: str) -> Recipe:
    """Front matter between `---` lines, then the body. A file without it is all body."""
    if not text.startswith("---\n"):
        return Recipe(name, name, (), text)
    front, _, body = text.removeprefix("---\n").partition("\n---\n")
    fields = dict(line.split(":", 1) for line in front.splitlines() if ":" in line)
    keywords = tuple(k.strip() for k in fields.get("keywords", "").split(",") if k.strip())
    return Recipe(name, fields.get("title", name).strip(), keywords, body)


def search(recipes: list[Recipe], query: str) -> list[Recipe]:
    """Recipes ranked by query words in the title and keywords (3 each) and the body (1 each).
    One title or keyword word must match, so a common word in a body alone returns nothing."""
    wanted = words(query)
    scored = []
    for recipe in recipes:
        named = len(wanted & words(recipe.title + " " + " ".join(recipe.keywords)))
        if named:
            scored.append((3 * named + len(wanted & words(recipe.body)), recipe.name, recipe))
    return [recipe for *_, recipe in sorted(scored, key=lambda s: (-s[0], s[1]))[:MAX_RESULTS]]


def words(text: str) -> set[str]:
    return set(WORD.findall(text.lower())) - STOP_WORDS


def slug(title: str) -> str:
    return "-".join(WORD.findall(title.lower()))[:60].strip("-")


def shorten(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"
