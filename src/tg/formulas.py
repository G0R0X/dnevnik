import re


def format_fractional_powers(text: str) -> str:
    def format_formula(match):
        return re.sub(r"\^\{\s*([+-]?)\s*(\d+)\s*/\s*(\d+)\s*\}",
                      r"^{\1\\frac{\2}{\3}}", match[0])

    return re.sub(r"\$\$[^$]+\$\$|\$[^$\n]+\$", format_formula, text)
