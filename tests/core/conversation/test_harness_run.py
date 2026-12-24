import httpx2

from evalkit.contracts.harness import RunMetadata
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation import simulated
from evalkit.core.conversation.harness_run import converse_on_harness
from evalkit.core.conversation.simulated import SimulatedReply, SimulatorSetup
from evalkit.core.harness import HarnessClient
from tests.fake_agents import FAKE_SETTINGS, fake_agent
from tests.fake_harness import FakeHarness


async def test_the_run_notes_a_conversation_the_simulated_user_did_not_see_in_full(monkeypatch):
    replies = iter(
        [
            SimulatedReply(message="And the zip?", stop=None, revealed=[]),
            SimulatedReply(message="", stop="done", revealed=[]),
        ]
    )

    async def fake(*args, **kwargs):
        return next(replies), kwargs["usage"]

    monkeypatch.setattr(simulated, "call_judge", fake)
    monkeypatch.setattr(simulated, "CONVERSATION_CHARS", 10)
    client = HarnessClient(
        fake_agent(settings=FAKE_SETTINGS),
        "client-key",
        transport=httpx2.ASGITransport(app=FakeHarness(conversation="stateless").app),
    )
    run = await converse_on_harness(
        client,
        await client.capabilities(),
        {"user": {"mode": "simulated", "goal": "fix my order"}, "max_turns": 3},
        input={"question": "hi"},
        files=None,
        file_refs=None,
        model=None,
        metadata=RunMetadata(experiment_id="7", case_id="c", repetition=0),
        simulator=SimulatorSetup(
            judge=JudgeSettings(base_url="http://judge.test/v1", model="m"),
            api_key="k",
            settings=None,
            cost_map={},
        ),
    )
    conversation = run.metrics["conversation"]
    assert conversation["ended_by"] == "user_done"
    assert conversation["notes"] == [
        "the conversation was too long to show the simulated user in full from message 2 on"
    ]
