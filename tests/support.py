import base64
from collections.abc import Callable
from io import BytesIO
from uuid import uuid4

from PIL import Image
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import SkipValidation

from agent.contracts import AgentOutput


class ScriptedModel(BaseChatModel):
    replies: list[SkipValidation[AIMessage | Callable[[list[BaseMessage]], AIMessage]]]

    @property
    def _llm_type(self):
        return "scripted-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self.replies:
            raise AssertionError("El agente llamó al modelo más veces que las previstas en la prueba.")
        reply = self.replies.pop(0)
        message = reply(messages) if callable(reply) else reply
        return ChatResult(generations=[ChatGeneration(message=message)])


def call(name, **args):
    args.setdefault("motivo", "Procesar la solicitud para la venta del evento.")
    if name == "consultar_estado_de_venta":
        args.setdefault("objetivo", "seguimiento")
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"tc-{uuid4().hex}"}])


def reply(message, proposal=None):
    return AIMessage(content=AgentOutput(message=message, proposal=proposal).model_dump_json())


def png_attachment() -> str:
    with Image.new("RGB", (3, 3), color="#ff8039") as image, BytesIO() as buffer:
        image.save(buffer, "PNG")
        return base64.b64encode(buffer.getvalue()).decode("ascii")
