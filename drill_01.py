# DRILL 01: core Python moves
# Run:  python drill_01.py
# Replace each `...` with your code. Type it, don't paste it.
# Stuck for 3 minutes? Answers are at the bottom. Read one, scroll back up,
# then type it without looking.


# 1. Return the names longer than n characters. Use a list comprehension.
def longer_than(names, n):
    ...


# 2. Return the last 3 items, newest first. Use slicing, no loop.
#    [1, 2, 3, 4, 5] -> [5, 4, 3]
def last_three_reversed(items):
    ...


# 3. Return a dict of how many times each word appears.
#    Use a plain dict and .get()
def count_words(text):
    ...


# 4. Return lines numbered from 1: ["1. tea", "2. coffee"]
#    Use enumerate and an f-string.
def numbered(items):
    ...


# 5. Combine two lists into a dict: ["a", "b"], [1, 2] -> {"a": 1, "b": 2}
def pair_up(keys, values):
    ...


# 6. Return the rooms sorted by price, most expensive first.
#    Each room is a dict: {"no": 101, "price": 50}
def by_price(rooms):
    ...


# 7. Convert text to int. Return None if it isn't a valid number.
def to_int(text):
    ...


# 8. This has a famous Python bug: the list is shared between calls.
#    Fix it so every call without a bag starts with a fresh list.
def add_item(item, bag=[]):
    bag.append(item)
    return bag


# ---------------- checks: don't edit ----------------

def check_1():
    assert longer_than(["Sal", "Hanna", "Abel"], 3) == ["Hanna", "Abel"]
    assert longer_than([], 3) == []

def check_2():
    assert last_three_reversed([1, 2, 3, 4, 5]) == [5, 4, 3]
    assert last_three_reversed([1, 2]) == [2, 1]

def check_3():
    assert count_words("go sal go") == {"go": 2, "sal": 1}
    assert count_words("") == {}

def check_4():
    assert numbered(["tea", "coffee"]) == ["1. tea", "2. coffee"]

def check_5():
    assert pair_up(["a", "b"], [1, 2]) == {"a": 1, "b": 2}

def check_6():
    rooms = [{"no": 101, "price": 50}, {"no": 102, "price": 90}, {"no": 103, "price": 70}]
    assert [r["no"] for r in by_price(rooms)] == [102, 103, 101]

def check_7():
    assert to_int("42") == 42
    assert to_int("4x2") is None

def check_8():
    assert add_item("a") == ["a"]
    assert add_item("b") == ["b"]
    assert add_item("c", ["x"]) == ["x", "c"]
    mine = []
    assert add_item("d", mine) is mine


if __name__ == "__main__":
    checks = [check_1, check_2, check_3, check_4, check_5, check_6, check_7, check_8]
    passed = 0
    for number, check in enumerate(checks, start=1):
        try:
            check()
            passed += 1
            print(f"{number}. PASS")
        except Exception as error:
            print(f"{number}. not yet ({type(error).__name__})")
    print(f"\n{passed}/{len(checks)}")


# ---------------- answers ----------------
#
# 1.  return [name for name in names if len(name) > n]
#
# 2.  return items[::-1][:3]
#
# 3.  counts = {}
#     for word in text.split():
#         counts[word] = counts.get(word, 0) + 1
#     return counts
#
# 4.  return [f"{i}. {item}" for i, item in enumerate(items, start=1)]
#
# 5.  return dict(zip(keys, values))
#
# 6.  return sorted(rooms, key=lambda room: room["price"], reverse=True)
#
# 7.  try:
#         return int(text)
#     except ValueError:
#         return None
#
# 8.  def add_item(item, bag=None):
#         if bag is None:
#             bag = []
#         bag.append(item)
#         return bag
#     Why: a default value is created once, when the function is defined,
#     so every call shares the same list.
