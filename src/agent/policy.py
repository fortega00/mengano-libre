from .contracts import AgentOutput

TRACK = "consultar_estado_de_venta"
REVIEW = "analizar_imagen_producto"
EFFECTS = {
    "confirm_return": "iniciar_devolucion",
    "accept_coupon": "generar_cupon",
    "accept_handoff": "derivar_humano",
}
TOOL_NAMES = (TRACK, REVIEW, *EFFECTS.values())


class TurnPolicy:
    def __init__(self, job, case):
        self.job = job
        self.case = case
        self.confirmed = case["proposal_kind"] if case["action"] == "confirm" else None
        self.declined_coupon = case["action"] == "decline" and case["proposal_kind"] == "accept_coupon"
        review = case["review"]
        self.new_attachment = job["has_image"] and (not review or not review["sent"] or review["job_id"] == job["id"])
        self.results = {}
        self.tracking_step = None
        self.tracking_objective = None

    @property
    def tracking(self) -> dict:
        return self.results.get(TRACK, {})

    def available_tools(self) -> dict:
        if self.confirmed and EFFECTS[self.confirmed] in self.results:
            return {}
        if self.confirmed in ("accept_coupon", "accept_handoff"):
            return {EFFECTS[self.confirmed]: "validated_proposal"}
        if not self.tracking:
            return {TRACK: "read_current_sale"}
        if self.confirmed == "confirm_return":
            eligibility = self.tracking["eligibility"]
            if eligibility["eligible"] or eligibility["reason"] == "already_cancelled":
                return {EFFECTS[self.confirmed]: "validated_proposal_and_tracking"}
        if self.new_attachment and self.tracking["tracked"]["status"] != "CANCELADA" and REVIEW not in self.results:
            return {REVIEW: "event_attachment_and_tracking"}
        return {}

    def required_tool(self) -> str | None:
        available = self.available_tools()
        if self.confirmed or self.job["kind"] == "verdict" or self.declined_coupon or self.new_attachment:
            return next(iter(available), None)
        return None

    def evidence(self) -> dict:
        return {
            "sale_id": self.job["sale_id"], "chat_id": self.job["chat_id"], "event_kind": self.job["kind"],
            "validated_action": self.case["action"], "proposal_kind": self.case["proposal_kind"],
            "proposal_id": (self.case["proposal"] or {}).get("id"),
            "has_image": self.job["has_image"], "operator_verdict": (self.case["review"] or {}).get("verdict"),
            "tracking_step": self.tracking_step,
            "eligibility": self.tracking.get("eligibility", self.case["eligibility"]),
        }

    def record_result(self, tool: str, result: dict, step: int, objective: str | None) -> None:
        if tool == TRACK and not result["ok"]:
            return
        self.results[tool] = result
        if tool == TRACK:
            self.tracking_step = step
            self.tracking_objective = objective

    def validate_proposal(self, output: AgentOutput) -> None:
        if self.tracking_objective == "consulta_elegibilidad" and output.proposal == "confirm_return":
            raise ValueError("Una consulta de elegibilidad requiere responder si puede devolver y esperar el pedido.")
        if self.tracking_objective != "solicitud_devolucion" or self.case["action"] or not self.tracking:
            return
        eligibility = self.tracking["eligibility"]
        review = self.case["review"]
        required = None
        if eligibility["eligible"] and not self.case["coupon"] and not (review and review["sent"] and not review["verdict"]):
            required = "confirm_return"
        elif eligibility["reason"] in ("deadline_exceeded", "delivery_date_unknown") and not self.case["ticket_number"]:
            required = "accept_handoff"
        if required and self.case["proposal_kind"] != required and output.proposal != required:
            raise ValueError(f"El pedido de devolución con esta elegibilidad requiere ofrecer proposal={required}.")

    def verified_output(self) -> AgentOutput | None:
        if self.declined_coupon and self.tracking:
            if self.tracking["tracked"]["status"] == "CANCELADA":
                return AgentOutput(message="El cupón quedó rechazado. La venta ya está cancelada.")
            eligibility = self.tracking["eligibility"]
            if eligibility["eligible"]:
                return AgentOutput(message="El cupón quedó rechazado. ¿Confirmás que querés iniciar la devolución?",
                                   proposal="confirm_return")
            return self._return_denied(eligibility["reason"])
        if not self.confirmed:
            return None
        effect = self.results.get(EFFECTS[self.confirmed])
        if self.confirmed == "confirm_return" and self.tracking and effect is None and not self.available_tools():
            return self._return_denied(self.tracking["eligibility"]["reason"])
        if effect is None:
            return None
        if not effect["ok"]:
            if self.confirmed == "confirm_return":
                return self._return_denied(effect["reason"])
            if effect["reason"] == "already_cancelled":
                return AgentOutput(message="La venta ya está cancelada. No pude aplicar el cupón.")
            if effect["reason"] == "coupon_already_issued":
                return AgentOutput(message="Ya hay un cupón emitido para esta compra.")
            return AgentOutput(message="No pude completar la solicitud. Podés pedir que la revise un operador.")
        if "coupon" in effect:
            return AgentOutput(message=f"Tu cupón de $5 es {effect['coupon']['code']}. Te quedás con el producto.")
        if "ticket_number" in effect:
            return AgentOutput(message=f"Un operador va a retomar tu consulta. Tu número de caso es {effect['ticket_number']}.")
        return AgentOutput(message="Inicié la devolución. La venta quedó cancelada y la operación se registró.")

    def _return_denied(self, reason: str) -> AgentOutput:
        if reason == "already_cancelled":
            return AgentOutput(message="La venta ya estaba cancelada.")
        if reason == "coupon_already_issued":
            return AgentOutput(message="El cupón ya fue emitido para esta compra. La devolución no se inició.")
        if reason == "review_pending":
            return AgentOutput(message="Un operador está revisando la foto. La devolución todavía no se inició.")
        message = {
            "deadline_exceeded": "Pasaron más de 30 días desde la entrega. La devolución estándar ya no está disponible.",
            "delivery_date_unknown": "No pude verificar la fecha de entrega para iniciar la devolución.",
        }.get(reason, "No pude iniciar la devolución de esta compra.")
        if self.case["ticket_number"]:
            return AgentOutput(message=f"{message} Un operador ya está revisando el caso {self.case['ticket_number']}.")
        return AgentOutput(message=f"{message} ¿Querés que derive tu consulta a un operador?", proposal="accept_handoff")
