"""Send a phone notification (via ntfy) for each new or reposted semester thesis
topic on the FSMB BaSaMa page.

First run:   records every topic already listed, sends nothing.
Later runs:  notifies about topics that are new, or whose date has become newer
             (supervisors repost old topics, which moves them back to the top).
Test:        python thesis_notifier.py --test   (sends one test notification)

Needs the environment variable NTFY_TOPIC (your private ntfy channel name).
"""
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import urlencode, urljoin

# --- Settings ---------------------------------------------------------------
# Notify if a topic is offered as this type, whatever else it is also offered as.
# Options: "Bachelor's", "Semester", "Master's", "Doctoral", "Student job"
WANTED_TYPE = "Semester"
# A few topics have no type ticked. Notify if the title matches this pattern.
UNTYPED_TITLE = r"\bSA\b|Semester"
# ----------------------------------------------------------------------------

LIST_URL = "https://classic.fsmb.de/en/basama-hiwi"
SEEN_FILE = Path(__file__).with_name("seen.json")
# Order of the tick-box columns in the page's table
TYPE_COLUMNS = ["Bachelor's", "Semester", "Master's", "Doctoral", "Student job"]


def fetch(url):
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "thesis-notifier/1.0"})
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read().decode("utf-8")
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)


def text(html):
    """Strip tags and tidy whitespace."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def parse_list(html):
    """Return (topics on this page, number of the last page), or ([], None) for a broken page."""
    topics = []
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        link = re.search(r'<a href="([^"]*/entry/(\d+)[^"]*)">(.*?)</a>', row, re.S)
        if not link:
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        institute = re.search(r'<a title="([^"]*)"', row)
        day, month, year = re.search(r"(\d\d)\.(\d\d)\.(\d\d)", cells[-1]).groups()
        topics.append({
            "id": link[2],
            "date": f"20{year}-{month}-{day}",
            "title": text(link[3]),
            "url": urljoin(LIST_URL, unescape(link[1])),
            "types": [name for name, cell in zip(TYPE_COLUMNS, cells[1:6]) if "fa-check" in cell],
            "institute": unescape(institute[1]) if institute else "",
        })
    if not topics and "Oops, an error occurred!" in html:
        return [], None  # the site itself fails on some pages
    if not topics:
        # Fail loudly: silence would look the same as "nothing new".
        raise RuntimeError("No topics found - the page layout has probably changed.")
    pages = re.findall(r'\[page\]" value="(\d+)"', html)
    return topics, max(map(int, pages), default=1)


def get_page(number):
    return parse_list(fetch(LIST_URL + "?" + urlencode({"tx_basama_basama[demand][page]": number})))


def is_wanted(topic):
    if not topic["types"]:
        return bool(re.search(UNTYPED_TITLE, topic["title"]))
    return WANTED_TYPE in topic["types"]


def get_supervisor(url):
    """The contact's name, or '' if it can't be read."""
    try:
        block = re.search(r"<address>(.*?)</address>", fetch(url), re.S)
        return text(re.split(r"<br\s*/?>", block[1])[0]) if block else ""
    except OSError:
        return ""


def notify(title, message, link=None):
    body = {"topic": os.environ["NTFY_TOPIC"], "title": title, "message": message}
    if link:
        body["click"] = link
    request = urllib.request.Request("https://ntfy.sh", json.dumps(body).encode("utf-8"))
    urllib.request.urlopen(request, timeout=30).close()


def save(seen):
    # One topic per line: {"topic ID": "date shown on the page"}
    SEEN_FILE.write_text(json.dumps(seen, indent=0, sort_keys=True), encoding="utf-8")


def first_run():
    # Record the whole list, so that a repost can be told apart from a new topic.
    topics, last = get_page(1)
    if last is None:
        raise RuntimeError("The site is failing on page 1 - try again later.")
    seen = {t["id"]: t["date"] for t in topics}
    with ThreadPoolExecutor(4) as pool:
        for number, (topics, ok) in enumerate(pool.map(get_page, range(2, last + 1)), 2):
            seen.update((t["id"], t["date"]) for t in topics)
            if ok is None:
                print(f"Skipped page {number}: the site returns an error for it.")
    save(seen)
    print(f"First run: recorded {len(seen)} existing topics from {last} pages.")


def find_new(seen):
    """Newest dates come first, so read until a page has nothing new (at least 2 pages).

    Returns (new and reposted topics, numbers of broken pages).
    """
    new, broken, number, last = {}, [], 1, 2
    while number <= last:
        topics, pages = get_page(number)
        if pages is None:
            broken.append(number)
        else:
            last = pages
            unseen = [t for t in topics if t["date"] > seen.get(t["id"], "")]
            new.update((t["id"], t) for t in unseen)
            if not unseen and number >= 2:
                break
        number += 1
    return list(new.values()), broken


def main():
    if "--test" in sys.argv:
        notify("Thesis notifier works", "You will get a message like this for each new topic.", LIST_URL)
        print("Test notification sent.")
        return
    if not SEEN_FILE.exists():
        first_run()
        return

    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    new, broken = find_new(seen)
    sent = 0
    for topic in reversed(new):  # oldest first
        if is_wanted(topic):
            details = [
                "Reposted topic" if topic["id"] in seen else "New topic",
                "Type: " + (", ".join(topic["types"]) or "not specified"),
                "Supervisor: " + (get_supervisor(topic["url"]) or "see page"),
                topic["institute"],
            ]
            notify(topic["title"], "\n".join(filter(None, details)), topic["url"])
            sent += 1
        # Save after each one, so a crash never causes repeats or losses.
        seen[topic["id"]] = topic["date"]
        save(seen)
    print(f"{len(new)} new or reposted topics, {sent} notifications sent.")
    if broken:
        # Makes the run show as failed, since new topics may be hidden there.
        sys.exit(f"The site returns an error for page(s) {broken}.")


if __name__ == "__main__":
    main()
