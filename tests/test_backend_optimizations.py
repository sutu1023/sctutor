import json

import httpx
from conftest import FakeModels, make_pptx
from test_learning import learning_data as learning_data
from test_learning import question_data
from test_tutor import run_turn

from sctutor.config import contains_term
from sctutor.knowledge import Review
from sctutor.learning import mastered, report
from sctutor.models import Models
from sctutor.policy import Policy, PolicyInput
from sctutor.quiz import Quiz
from sctutor.retrieval import Retriever, ingest


def test_word_boundary_matching_for_aliases_and_policy(store, learning_data):
    k, cs, _ = learning_data
    assert contains_term("REST API 设计", "API")
    assert contains_term("API接口", "API")
    assert not contains_term("rapid growth", "API")
    assert not contains_term("diff command", "if")
    assert contains_term("if (x > 0)", "if")
    assert contains_term("COPILOT是什么", "copilot")
    assert not contains_term("xyz", "[a-z]")
    assert contains_term("regex [a-z] match", "[a-z]")

    k.add_extraction(
        {"concepts": [{"name": "Copilot", "page_ids": cs["Copilot"]["pages"], "aliases": ["API"]}]},
        cs["Copilot"]["pages"],
    )
    api_alias = next(a for a in k.aliases() if a["name"] == "API")
    k.review("aliases", api_alias["id"], Review(status="approved"))
    assert "Copilot" not in k.expand("rapid prototyping")
    assert "Copilot" in k.expand("如何调用 API")

    policy = Policy(store)
    # Teacher blocking stays conservative (substring), unlike alias expansion.
    policy.save(PolicyInput(blocked_keywords=["class", "hash"]))
    assert policy.assess("Python class定义")["blocked"]
    assert policy.assess("subclasses and classic patterns")["blocked"]
    assert policy.assess("HashMap 的实现")["blocked"]
    assert not policy.assess("列表推导式")["blocked"]


async def test_models_temperature_openai_json_fences_and_client_reuse(settings, store):
    seen = []

    def respond(request):
        body = json.loads(request.content)
        seen.append(body)
        if body["temperature"] == 0.0:
            content = "```JSON\r\n{\"passed\": true}\r\n```"
        else:
            content = "```\n{\"text\": \"hint\"}\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    settings.llm_profile = "openai-json"
    model = Models(settings, store, httpx.MockTransport(respond))
    first = await model.chat("sys", {"a": 1}, purpose="check")
    client_one = model._client
    second = await model.chat("sys", {"a": 2}, purpose="generate")
    assert first == {"passed": True}
    assert second == {"text": "hint"}
    assert model._client is client_one
    assert seen[0]["temperature"] == 0.0
    assert seen[1]["temperature"] == 0.2
    assert seen[0]["response_format"] == {"type": "json_object"}
    assert "thinking" not in seen[0]
    await model.close()
    assert model._client is None


async def test_retriever_cache_and_configurable_query_prefix(tmp_path, store, corpus):
    folder, model = corpus
    retriever = Retriever(store, model, query_prefix="")
    first = await retriever.search("Copilot")
    assert first[0]["page"] == 1
    assert model.embed_calls[-1] == ["Copilot"]
    cached_entry = retriever._cache[None]
    second = await retriever.search("Copilot")
    assert second[0]["id"] == first[0]["id"]
    assert retriever._cache[None] is cached_entry

    make_pptx(folder / "sample.pptx", ("GitHub Copilot updated", "Python updated"))
    await ingest(store, model, folder)
    third = await retriever.search("Copilot")
    assert third[0]["id"] != first[0]["id"]
    assert retriever._cache[None] is not cached_entry


async def test_mastery_requires_two_distinct_questions(store, learning_data):
    k, cs, model = learning_data
    now = [1000.0]
    quiz = Quiz(store, model, lambda: now[0])
    q1 = quiz.add_question(question_data(cs["Copilot"]))["id"]
    q2 = quiz.add_question({**question_data(cs["Copilot"]), "prompt": "第二个独立问题？"})["id"]
    quiz.review_question(q1, "approved")

    # Answering the same question twice across two quizzes must not reach mastery.
    for idx in range(2):
        started = await quiz.start(1, concept_id=cs["Copilot"]["id"])
        item = started["items"][0]
        await quiz.submit(item["id"], "Copilot", 1, f"same-q-{idx}")
        quiz.finish(started["id"])
        now[0] += 10
    assert not mastered(store, [cs["Copilot"]["id"]])

    # Approving and answering a second distinct question reaches mastery.
    quiz.review_question(q2, "approved")
    started = await quiz.start(1, concept_id=cs["Copilot"]["id"])
    item = started["items"][0]
    assert store.query("SELECT question_id FROM quiz_items WHERE id=?", (item["id"],))[0]["question_id"] == q2
    await quiz.submit(item["id"], "Copilot", 1, "distinct-q")
    quiz.finish(started["id"])
    assert mastered(store, [cs["Copilot"]["id"]])
    rep = report(store, k, now=now[0] + 10)
    copilot = next(x for x in rep["concepts"] if x["id"] == cs["Copilot"]["id"])
    assert copilot["distinct_successes"] == 2
    assert "已达掌握门槛" in copilot["reason"]


async def test_review_failure_reschedules_and_selection_avoids_recent(store, learning_data):
    k, cs, model = learning_data
    now = [1000.0]
    quiz = Quiz(store, model, lambda: now[0])
    q1 = quiz.add_question(question_data(cs["Copilot"]))["id"]
    q2 = quiz.add_question({**question_data(cs["Copilot"]), "prompt": "另一道题？"})["id"]
    quiz.review_question(q1, "approved")
    quiz.review_question(q2, "approved")

    first = await quiz.start(1, concept_id=cs["Copilot"]["id"])
    assert first["items"][0]["type_label"] == "单选"
    first_qid = store.query("SELECT question_id FROM quiz_items WHERE id=?", (first["items"][0]["id"],))[0]["question_id"]
    await quiz.submit(first["items"][0]["id"], "其他", 1, "fail-1")
    await quiz.submit(first["items"][0]["id"], "其他", 2, "fail-2")
    quiz.finish(first["id"])

    # Next non-review quiz prefers the unseen question.
    second = await quiz.start(1, concept_id=cs["Copilot"]["id"])
    second_qid = store.query("SELECT question_id FROM quiz_items WHERE id=?", (second["items"][0]["id"],))[0]["question_id"]
    assert second_qid != first_qid
    quiz.cancel(second["id"])

    # Failing a due review schedules a new 1-day follow-up review.
    due_task = quiz.reviews()[0]
    assert due_task["bucket"] == "upcoming"
    assert due_task["concepts"] == ["Copilot"]
    assert due_task["type_label"] == "单选"
    now[0] += 86401
    assert quiz.reviews()[0]["bucket"] == "due"
    review_quiz = await quiz.start(1, review_id=due_task["id"])
    await quiz.submit(review_quiz["items"][0]["id"], "其他", 1, "rev-fail-1")
    await quiz.submit(review_quiz["items"][0]["id"], "其他", 2, "rev-fail-2")
    quiz.finish(review_quiz["id"])
    all_reviews = quiz.reviews()
    assert len(all_reviews) == 4
    assert any(r["status"] == "pending" and r["interval"] == 1 and r["due"] == now[0] + 86400 for r in all_reviews)


async def test_quiz_hint_hides_answer_and_rubric_from_generator(store, learning_data):
    _, cs, _ = learning_data
    seen = {}

    class InspectHint(FakeModels):
        async def chat(self, system, payload, tid=None, purpose="generate"):
            seen[purpose] = payload
            if purpose == "quiz-hint":
                return {"text": "想想编程辅助工具的概念。"}
            if purpose == "quiz-hint-check":
                return {"passed": True, "level_ok": True, "supported": True, "reason": "ok"}
            return await super().chat(system, payload, tid, purpose)

    quiz = Quiz(store, InspectHint())
    qid = quiz.add_question(question_data(cs["Copilot"]))["id"]
    quiz.review_question(qid, "approved")
    started = await quiz.start(1)
    await quiz.submit(started["items"][0]["id"], "其他", 1, "hint-check-req")
    assert "answer" not in seen["quiz-hint"]["question"]
    assert "rubric" not in seen["quiz-hint"]["question"]
    assert "hint" not in seen["quiz-hint"]["question"]
    assert seen["quiz-hint-check"]["question"]["answer"] == "Copilot"


async def test_batched_history_and_context_parity(store, corpus):
    _, model = corpus
    t1, _, sid = await run_turn(store, model, message="Copilot 是什么")
    t2, _, _ = await run_turn(store, model, "upgrade", "", t1["id"], sid)
    t3, _, _ = await run_turn(store, model, "followup", "再解释一下", None, sid)
    history = store.history(sid)
    assert [t["id"] for t in history] == [t1["id"], t2["id"], t3["id"]]
    assert [t["level"] for t in history] == [1, 2, 2]
    assert store.turn(t3["id"]) == history[2]
    ctx = store.context(sid, t3["id"])
    assert len(ctx) == 2 and ctx[0]["question"] == "Copilot 是什么"

def test_models_client_closed_when_event_loop_changes(settings, store):
    import asyncio

    def respond(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "{\"ok\": true}"}}]})

    model = Models(settings, store, httpx.MockTransport(respond))
    asyncio.run(model.chat("sys", {}, purpose="check"))
    first = model._client
    asyncio.run(model.chat("sys", {}, purpose="check"))
    assert model._client is not first and first.is_closed
    asyncio.run(model.close())
    assert model._client is None
