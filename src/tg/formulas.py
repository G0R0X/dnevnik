import re


def _display_long_formula(match):
    prefix, formula, punctuation = match.groups()
    if prefix.lstrip().startswith("|") or (len(formula) < 55 and formula.count("=") < 3):
        return match[0]
    block = f"$${formula}{punctuation}$$"
    return f"{prefix.rstrip()}\n\n{block}" if prefix.strip() else block


def format_formulas(text: str) -> str:
    def format_formula(match):
        formula = re.sub(r"\\[dt]frac(?![a-zA-Z])", r"\\frac", match[0])
        return re.sub(r"\^\{\s*([+-]?)\s*(\d+)\s*/\s*(\d+)\s*\}",
                      r"^{\1\\frac{\2}{\3}}", formula)

    text = re.sub(r"\$\$[^$]+\$\$|\$[^$\n]+\$", format_formula, text)
    return re.sub(r"^(.*?)(?<![\\$])\$([^$\n]+)\$([.,;:]?)[ \t]*$",
                  _display_long_formula, text, flags=re.MULTILINE)
