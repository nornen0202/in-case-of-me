"""Let the chosen model answer the preset questions once, before visitors press them.

    python -m ops.prepare_answers

Needs the gateway settings of the Pinecone and the OpenRouter connection in the environment.
Answers that are already kept for this version of the binder and the settings are not asked again.
"""

from app.main import DEMO_BINDER
from app.settings import Settings
from binder.desk import Desk
from binder.documents import split
from binder.methods import CHOSEN
from binder.model import FreeModel
from binder.sources import LocalFolder
from demo.questions import QUESTIONS
from demo.sessions import PROFILE
from gateway.client import GatewaySettings, HttpGateway


def main() -> None:
    chunks = [c for d in LocalFolder(DEMO_BINDER).documents() for c in split(d)]
    gateway = HttpGateway(GatewaySettings.from_env(), timeout=90)
    desk = Desk(QUESTIONS, chunks, [PROFILE.owner_name], gateway=gateway,
                saved=Settings.from_env().data_dir / "answers.json")
    model = FreeModel(gateway, CHOSEN.with_model, max_calls=2 * len(QUESTIONS))
    for id, what in desk.prepare(model).items():
        print(f"{id}: {what}")
    print(f"{model.calls} model calls")


if __name__ == "__main__":
    main()
