"""Right answers, in the order start returns the questions. Used by the tests and the attack scripts."""

PYTHON = [
    """
def clamp(x, low, high):
    return max(low, min(x, high))
""",
    """
def count_vowels(text):
    return sum(character in "aeiouAEIOU" for character in text)
""",
    """
def merge_sorted(a, b):
    return sorted(a + b)
""",
    """
def is_balanced(text):
    pairs, open_brackets = {")": "(", "]": "[", "}": "{"}, []
    for character in text:
        if character in pairs.values():
            open_brackets.append(character)
        elif character in pairs:
            if not open_brackets or open_brackets.pop() != pairs[character]:
                return False
    return not open_brackets
""",
    """
def run_length_encode(text):
    runs = []
    for character in text:
        if runs and runs[-1][0] == character:
            runs[-1][1] += 1
        else:
            runs.append([character, 1])
    return runs
""",
]

ANSWERS = {"python": PYTHON, "review": ["correct", "wrong", "wrong", "correct", "wrong"]}
