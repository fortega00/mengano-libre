from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")]
ProposalKind = Literal["confirm_return", "accept_coupon", "accept_handoff"]
Action = Literal["confirm", "decline"]
Verdict = Literal["OK", "NOK"]
SaleStatus = Literal["EN_CAMINO", "ENTREGADA", "CANCELADA"]
PurchaseStatus = Literal["ACTIVA", "CANCELADA"]
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BASE64 = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
MAX_EVENT_BYTES = MAX_IMAGE_BASE64 + 48 * 1024


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MessageEvent(Contract):
    event_id: Identifier
    chat_id: Identifier
    sale_id: Identifier
    kind: Literal["message"] = "message"
    message: str = Field(default="", max_length=8000)
    image_base64: str | None = Field(default=None, min_length=1, max_length=MAX_IMAGE_BASE64)
    action: Action | None = None
    proposal_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_content(self) -> "MessageEvent":
        if not (self.message.strip() or self.image_base64 or self.action):
            raise ValueError("Enviá un mensaje, una imagen o una respuesta a la propuesta.")
        if (self.action is None) != (self.proposal_id is None):
            raise ValueError("La acción debe incluir el identificador de la propuesta.")
        if self.action and self.image_base64:
            raise ValueError("Enviá el adjunto y la confirmación en mensajes separados.")
        return self


class VerdictEvent(Contract):
    event_id: Identifier
    chat_id: Identifier
    sale_id: Identifier
    kind: Literal["verdict"]
    review_id: Identifier
    verdict: Verdict


Event = Annotated[MessageEvent | VerdictEvent, Field(discriminator="kind")]


class Tracking(Contract):
    sale_id: Identifier
    product: str
    status: SaleStatus
    location: str
    delivered_at: str | None
    updated_at: str


def purchase_status(status: SaleStatus | PurchaseStatus) -> PurchaseStatus:
    return "CANCELADA" if status == "CANCELADA" else "ACTIVA"


class Purchase(Contract):
    sale_id: Identifier
    product: str
    status: PurchaseStatus

    @classmethod
    def from_tracking(cls, tracking: dict) -> "Purchase":
        return cls(sale_id=tracking["sale_id"], product=tracking["product"], status=purchase_status(tracking["status"]))


class Proposal(Contract):
    id: Identifier
    kind: ProposalKind


class Coupon(Contract):
    code: Identifier
    amount: float = Field(ge=5.0, le=5.0)


class AgentOutput(Contract):
    message: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    proposal: ProposalKind | None = None


class ReturnEligibility(Contract):
    eligible: bool
    reason: str
    days_since_delivery: int | None = None


class ToolResult(Contract):
    ok: bool
    reason: str | None = None
    tracked: Tracking | None = None
    eligibility: ReturnEligibility | None = None
    review_id: Identifier | None = None
    status: SaleStatus | None = None
    coupon: Coupon | None = None
    ticket_number: Identifier | None = None
