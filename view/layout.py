"""Shared look for every config / dashboard embed (view/layout.py).

All the information lives in the embed description, laid out as:

    **🎫 Section title**            <- bold heading
    ▸ **Label:** value              <- one line per setting
    ━━━━━━━━━━━━━━━━━━━━            <- divider line between sections
    **🔘 Next section**
    ...

Inside one section, repeated items (the buttons of a ticket panel, the lock categories, ...) are
separated by a thin line so each block is easy to tell apart.
"""
import discord

DIV = "━" * 20      # between major sections
THIN = "┄" * 20     # between repeated items inside a section
LIMIT = 4000        # embed descriptions hold 4096 characters; keep a safety margin


def bold(text: str) -> str:
    return f"**{text}**"


def line(label: str, value, bullet: str = "▸") -> str:
    """`▸ **Label:** value`"""
    return f"{bullet} **{label}:** {value}"


def section(heading: str, *rows: str) -> str:
    """A bold heading followed by its rows (empty rows are skipped)."""
    body = "\n".join(r for r in rows if r)
    return f"**{heading}**\n{body}" if body else f"**{heading}**"


def items(blocks: list, divider: str = THIN) -> str:
    """Repeated blocks separated by a thin line."""
    return f"\n{divider}\n".join(b for b in blocks if b)


def join(*sections: str, divider: str = DIV) -> str:
    """Sections separated by a divider line. Falsy sections are skipped."""
    text = f"\n{divider}\n".join(s for s in sections if s)
    return text if len(text) <= LIMIT else text[: LIMIT - 1] + "…"


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def embed(title: str, *sections: str, color: discord.Color = None, footer: str = None,
          author: str = None, intro: str = None) -> discord.Embed:
    """Builds a config embed: bold title (the embed title), optional intro, then divided sections."""
    from view.theme import DARK_BLUE
    parts = []
    if intro:
        parts.append(intro)
    parts.extend(sections)
    e = discord.Embed(title=title, description=join(*parts), color=color or DARK_BLUE)
    if author:
        e.set_author(name=author)
    if footer:
        e.set_footer(text=footer)
    return e
