"""Download a Qasper validation subset for the retrieval evaluation.

The datasets-server `/rows` endpoint returns the two outer sequences columnar
(field -> list); everything below them is already a normal list of dicts.
"""

import json
import time
from pathlib import Path

import httpx

BASE = "https://datasets-server.huggingface.co/rows"
BACKEND_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = BACKEND_ROOT / ".var/eval"
RAW = str(DATA_DIR / "qasper_validation_raw.json")
SUBSET = str(DATA_DIR / "qasper_validation_40.json")
TARGET_PAPERS = 40


def unfold_paper(row: dict) -> dict:
    ft = row["full_text"]
    full_text = [
        {"section_name": ft["section_name"][i], "paragraphs": ft["paragraphs"][i]}
        for i in range(len(ft["section_name"]))
    ]

    qa = row["qas"]
    qas = []
    for i in range(len(qa["question"])):
        cols = qa["answers"][i]
        answers = [
            {
                "annotation_id": cols["annotation_id"][j],
                "worker_id": cols["worker_id"][j],
                "answer": cols["answer"][j],
            }
            for j in range(len(cols["annotation_id"]))
        ]
        question = {k: qa[k][i] for k in qa if k != "answers"}
        question["answers"] = answers
        qas.append(question)

    paper = {k: row[k] for k in row if k not in ("full_text", "qas")}
    paper["full_text"] = full_text
    paper["qas"] = qas
    return paper


def fetch_all() -> list[dict]:
    papers: list[dict] = []
    offset = 0
    with httpx.Client(timeout=120) as client:
        while True:
            response = client.get(
                BASE,
                params={
                    "dataset": "allenai/qasper",
                    "config": "qasper",
                    "split": "validation",
                    "offset": offset,
                    "length": 100,
                },
            )
            response.raise_for_status()
            body = response.json()
            batch = [item["row"] for item in body["rows"]]
            papers.extend(unfold_paper(row) for row in batch)
            print(f"offset={offset} batch={len(batch)} total={len(papers)}")
            if len(batch) < 100:
                break
            offset += len(batch)
            time.sleep(0.3)
    return papers


def _gold(question: dict) -> tuple[bool, list[str]]:
    """Union of evidence paragraphs across annotations; answerable if any has it."""
    evidence: list[str] = []
    answerable = False
    for annotation in question["answers"]:
        answer = annotation["answer"]
        if answer.get("unanswerable"):
            continue
        spans = answer.get("evidence") or []
        if spans:
            answerable = True
            evidence.extend(s for s in spans if s)
    return answerable, list(dict.fromkeys(evidence))


def compact(paper: dict) -> dict | None:
    questions = []
    for question in paper["qas"]:
        answerable, evidence = _gold(question)
        extractive: list[str] = []
        yes_no = None
        free_form = ""
        for annotation in question["answers"]:
            answer = annotation["answer"]
            extractive.extend(answer.get("extractive_spans") or [])
            if answer.get("yes_no") is not None:
                yes_no = answer["yes_no"]
            if answer.get("free_form_answer"):
                free_form = answer["free_form_answer"]
        questions.append(
            {
                "id": question["question_id"],
                "question": question["question"],
                "search_query": question.get("search_query") or question["question"],
                "answerable": answerable,
                "gold_evidence": evidence,
                "extractive_spans": list(dict.fromkeys(extractive)),
                "yes_no": yes_no,
                "free_form": free_form,
            }
        )
    answerable = [q for q in questions if q["answerable"]]
    if len(answerable) < 3:
        return None
    captions = (paper.get("figures_and_tables") or {}).get("caption", [])
    return {
        "id": paper["id"],
        "title": paper["title"],
        "sections": paper["full_text"],
        "captions": [c for c in captions if c and c.strip()],
        "questions": questions,
    }


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if Path(RAW).exists():
        with open(RAW, encoding="utf-8") as handle:
            papers = json.load(handle)
        print("loaded raw", len(papers))
    else:
        papers = fetch_all()
        with open(RAW, "w", encoding="utf-8") as handle:
            json.dump(papers, handle, ensure_ascii=False)
        print("saved raw", len(papers))

    selected = [c for c in (compact(p) for p in papers) if c]
    selected.sort(key=lambda item: item["id"])
    selected = selected[:TARGET_PAPERS]
    with open(SUBSET, "w", encoding="utf-8") as handle:
        json.dump({"papers": selected}, handle, ensure_ascii=False)
    total_q = sum(len(p["questions"]) for p in selected)
    answerable_q = sum(1 for p in selected for q in p["questions"] if q["answerable"])
    print(
        f"saved {SUBSET}: papers={len(selected)} questions={total_q} "
        f"answerable={answerable_q} unanswerable={total_q - answerable_q}"
    )


if __name__ == "__main__":
    main()
