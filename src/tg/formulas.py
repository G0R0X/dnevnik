import re


def format_formulas(text: str) -> str:
    def format_formula(match):
        formula = re.sub(r"\\[dt]frac(?![a-zA-Z])", r"\\frac", match[0])
        return re.sub(r"\^\{\s*([+-]?)\s*(\d+)\s*/\s*(\d+)\s*\}",
                      r"^{\1\\frac{\2}{\3}}", formula)

    return re.sub(r"\$\$[^$]+\$\$|\$[^$\n]+\$", format_formula, text)
