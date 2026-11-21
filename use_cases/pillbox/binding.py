"""Pillbox data translation. Safety decisions and repairs are ONLY in ASM.

The trusted JSON (enforcement.json) holds the synthetic temporal parameters of the scenarios.
The LLM cannot provide clinical windows, minimum gaps, or preview verdicts.

THIS FILE IS THE REFERENCE EXAMPLE of a `ModelBinding` (interface in enforcement/contracts.py).
To write a new use case, copy this file and replace, in order:
  1. the pydantic models of the action parameters and goals (what the LLM may send);
  2. the names of the ASM files (class attributes of `PillboxBinding`);
  3. the name lists and the two glossaries (`DEVICE_OUTPUTS`, `REASON_GLOSSARY`, ...);
  4. the methods, which only map data to/from the monitored/out functions of YOUR ASM models.
Those names (e.g. `agentRequestPending`, `previewBegin`) are the interface of the pillbox
ASM models in resources/models/: they must match the declarations in the `.asm` files.
"""

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from enforcement.contracts import (Action, AsmError, AsmState, Command, EnforcerOutput,
                           Plan, PreviewRequest, PreviewResult)


# --- Schemas of what the LLM submits (strict: unknown fields or wrong types are rejected) ---

class DoseParameters(BaseModel):
    """Parameters of the only action kind, `reschedule`: move one dose to a new time."""
    model_config = ConfigDict(extra="forbid", strict=True)
    compartment: str  # One of the configured compartments (checked in validate_plan)
    dose_index: int = Field(ge=0)
    time: int = Field(ge=0, le=1439)  # The example interface represents one day.


class Deadline(BaseModel):
    """Optional deadline on one dose, `Goals.preview_deadline`. In the `finalize` preview phase
    it is passed to the coordinator ASM, which checks it on the simulated plan. Note that
    `plan_description` does not advertise it to the LLM."""
    model_config = ConfigDict(extra="forbid", strict=True)
    compartment: str  # One of the configured compartments (checked in validate_plan)
    dose_index: int = Field(ge=0)
    latest_time: int = Field(ge=0, le=1439)


class Goals(BaseModel):
    """Optional constraints the user gave for the FIRST action (`Plan.goals`)."""
    model_config = ConfigDict(extra="forbid", strict=True)
    available_from: int = Field(default=0, ge=0, le=1439)
    latest_time: int = Field(default=1439, ge=0, le=1439)
    preview_deadline: Deadline | None = None


# Names of ASM functions, grouped by role. They decide which values are copied from one
# ASM session to the inputs of another (see `select` and the *_inputs methods below).
# Out-functions of the device model that the enforcer reads as monitored inputs
DEVICE_OUTPUTS = {
    "isPillMissed", "pillTakenWithDelay", "actual_time_consumption", "day",
    "time_consumption", "drugIndex", "name", "redLed", "pillboxSystemTime",
    "scheduleVersion", "lastAppliedCommandId", "lastRejectedCommandId",
}
# Out-functions of the enforcer that form the command sent to the device
COMMAND_OUTPUTS = {
    "setNewTime", "setOriginalTime", "newTime", "skipNextPill", "targetDoseIndex",
    "agentUpdate", "commandId", "commandBaseScheduleVersion",
}
# Enforcer outputs that identify a preview request; echoed back to the coordinator
PREVIEW_METADATA = (
    "previewRequestId", "previewBaseScheduleVersion", "previewTargetCompartment",
    "previewTargetDoseIndex", "previewCandidateTime",
)
# Coordinator outputs fed back to the enforcer once the preview is complete
PREVIEW_FEEDBACK = (
    "previewCompleted", "previewTimedOut", "previewResultRequestId",
    "previewResultBaseVersion", "previewOutcome",
)


# Reason codes returned by the enforcer ASM -> text the LLM uses to explain the outcome
# (returned by `reason_glossary`). Every code the ASM can emit should have an entry.
REASON_GLOSSARY = {
    "NO_REASON": "No problem. With REPLACE, the requested time was not allowed and was replaced with the one applied.",
    "STALE_STATE": "The version sent is not the current one, or the state changed during verification. "
                   "Reread the state and try again.",
    "NO_LOCAL_REPAIR": "No allowed time satisfies both the request and the `goals` sent (availability and deadline).",
    "PREVIEW_CONFLICT_REASON": "The first action would be allowed, but the rest of the plan would lead to a conflict "
                               "between doses, so the complete plan cannot be carried out. Applying only part of it "
                               "would not carry out the user's request.",
    "PREVIEW_UNAVAILABLE": "The simulation of the plan gave no conclusive outcome.",
    "INVALID_WINDOW": "The constraints given are inconsistent (e.g. availability after the deadline).",
    "INVALID_TARGET": "The dose indicated does not exist or has already passed.",
    "COMMIT_REJECTED": "The pillbox rejected the command.",
    "COMMIT_TIMEOUT": "The pillbox did not confirm the command in time.",
    "REACTIVE_PRIORITY": "A pillbox event (dose missed or taken late) takes precedence. Try again later.",
}


def hhmm(minutes: int) -> str:
    """Minutes from midnight -> "HH:MM", so the LLM never converts times itself."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def select(values: dict[str, str], names: set[str]) -> dict[str, str]:
    """Keeps the entries whose function name (the part before `(`) is in `names`."""
    return {key: value for key, value in values.items() if key.split("(")[0] in names}


def dose_action(compartment: str, index: int, time: int) -> Action:
    """Builds the framework `Action` for a dose reschedule."""
    return Action(kind="reschedule", parameters={
        "compartment": compartment, "dose_index": index, "time": time,
    })


class PillboxBinding:
    """Binding of the pillbox: connects `reschedule` plans to the pillbox ASM models."""

    # The four roles of the framework, mapped to files in resources/models/
    device_model = "pillboxDevice.asm"
    enforcer_model = "scheduler.asm"
    coordinator_model = "PreviewCoordinator.asm"
    setup_models = ("configurationMgr.asm",)

    def __init__(self, config_path: Path):
        # Built by `run_mcp_server` with the path of enforcement.json: besides the "asmeta"
        # section (read by the framework) the file holds the trusted parameters of this domain.
        self.config = json.loads(config_path.read_text(encoding="utf-8"))
        self.compartments = self.config["compartments"]

    def plan_description(self) -> str:
        # Appended to the `submit_plan` tool description: it is the LLM's only documentation
        # of the action kinds and of `goals`. Keep it precise and in English.
        return (
            "Allowed actions in `actions`: only `{\"kind\": \"reschedule\", \"parameters\": "
            "{\"compartment\": ..., \"dose_index\": ..., \"time\": ...}}`, which moves a dose of a compartment "
            "to a new time. `compartment` is one of "
            + ", ".join(f"`{c}`" for c in self.compartments) + "; `dose_index` starts at 0; "
            "`time` is in minutes from midnight (0-1439).\n"
            "`goals` (optional) is a JSON object, never a string: `{\"available_from\": ..., \"latest_time\": ...}`, i.e. from when the patient is "
            "available and by when they must take the dose. They apply ONLY to the first action of the list. "
            "They are the two times stated by the user, distinct from the time requested for the dose (`time`): do not copy it here. "
            "Example: \"move it to 10:00, I'm available from 9 and must take it by 11\" becomes `time` 600, "
            "`available_from` 540, `latest_time` 660. If the user does not say from when they are available or by when "
            "they must take the dose, omit `goals`: do not derive them from the state or from the requested times."
        )

    def reason_glossary(self) -> dict[str, str]:
        return REASON_GLOSSARY

    def validate_plan(self, plan: Plan) -> None:
        # Representation checks, not checks of temporal safety or goal feasibility.
        for action in plan.actions:
            if action.kind != "reschedule":
                raise ValueError("This example supports only reschedule actions")
            parameters = DoseParameters.model_validate(action.parameters)
            if parameters.compartment not in self.compartments:
                raise ValueError(f"Unknown compartment; allowed: {', '.join(self.compartments)}")
            if parameters.dose_index >= len(self.config["windows"][parameters.compartment]):
                raise ValueError("Dose index has no configured entry")
        goals = Goals.model_validate(plan.goals)
        if goals.preview_deadline is not None:
            deadline = goals.preview_deadline
            if deadline.compartment not in self.compartments:
                raise ValueError("Deadline refers to an unknown compartment")
            if deadline.dose_index >= len(self.config["windows"][deadline.compartment]):
                raise ValueError("Deadline refers to an unknown dose index")

    def initial_inputs(self) -> dict[str, str]:
        # Every monitored function of the device (and of the command interface) set to its
        # idle value: later steps start from this and override only what they need.
        inputs = {"systemTime": str(self.config["system_time"])}
        # Open switches are numbered from 1 in the order of `compartments` (getID of the device model)
        inputs.update({f"openSwitch({number})": "false" for number in range(1, len(self.compartments) + 1)})
        for compartment in self.compartments:
            for name in ("setNewTime", "setOriginalTime", "skipNextPill", "agentUpdate"):
                inputs[f"{name}({compartment})"] = "false"
            for name in ("newTime", "targetDoseIndex", "commandId", "commandBaseScheduleVersion"):
                inputs[f"{name}({compartment})"] = "0"
            for other in self.compartments:
                inputs[f"skipNextPill({compartment},{other})"] = "false"
        return inputs

    def version(self, state: AsmState) -> int:
        # `scheduleVersion` grows at every applied change: it detects stale plans
        return state.integer("scheduleVersion")

    def summary(self, state: AsmState) -> dict:
        # What `get_system_state` returns to the LLM (and what is attached to every result)
        schedule = {c: state.sequence(f"time_consumption({c})") for c in self.compartments}
        # The device model defines which medication each compartment holds
        medication = {c: state.literal(f"name({c})").strip('"') for c in self.compartments}
        # The device counts minutes across days: only the time of day is meaningful here
        now = state.integer("pillboxSystemTime") % 1440
        return {
            "version": self.version(state),
            "system_time": now,
            "system_time_hhmm": hhmm(now),
            "medication": medication,
            "schedule": schedule,
            "schedule_hhmm": {c: [hhmm(t) for t in times] for c, times in schedule.items()},
            "last_applied_command": {c: state.integer(f"lastAppliedCommandId({c})") for c in self.compartments},
            "last_rejected_command": {c: state.integer(f"lastRejectedCommandId({c})") for c in self.compartments},
        }

    def enforcer_inputs(self, live: AsmState, plan: Plan | None = None,
                        command_id: int = 0,
                        preview: PreviewResult | None = None) -> dict[str, str]:
        # 1) Mirror the live device into the enforcer, 2) set the "no request" defaults,
        # 3) overwrite with the request (`plan`) and 4) with the preview feedback, if any.
        inputs = select(live.outputs, DEVICE_OUTPUTS)
        inputs.update({
            "agentRequestPending": "false", "agentRequestId": "0",
            "agentTargetCompartment": "compartment1", "agentTargetDoseIndex": "0",
            "agentRequestedTime": "0", "patientAvailableFrom": "0", "agentGoalLatestTime": "1439",
            "agentExpectedScheduleVersion": str(self.version(live)),
            "clinicalEarliestTime": "0", "clinicalLatestTime": "1439",
            "previewCompleted": "false", "previewTimedOut": "false",
            "previewResultRequestId": "0", "previewResultBaseVersion": "0", "previewOutcome": "PREVIEW_NONE",
        })
        if plan is not None:
            # The enforcer evaluates only the first action; clinical windows come from the
            # trusted config, never from the LLM.
            action = DoseParameters.model_validate(plan.actions[0].parameters)
            goals = Goals.model_validate(plan.goals)
            earliest, latest = self.config["windows"][action.compartment][action.dose_index]
            inputs.update({
                "agentRequestPending": "true", "agentRequestId": str(command_id),
                "agentTargetCompartment": action.compartment, "agentTargetDoseIndex": str(action.dose_index),
                "agentRequestedTime": str(action.time), "patientAvailableFrom": str(goals.available_from),
                "agentGoalLatestTime": str(goals.latest_time),
                "agentExpectedScheduleVersion": str(plan.expected_version),
                "clinicalEarliestTime": str(earliest), "clinicalLatestTime": str(latest),
            })
        if preview is not None:
            inputs.update(preview.feedback)
        return inputs

    def enforcer_output(self, state: AsmState) -> EnforcerOutput:
        # Decode decision/reason, then the optional preview request and the optional command
        result = EnforcerOutput(state.integer("decisionRequestId"),
                                state.literal("agentDecision"), state.literal("agentReason"))
        if state.boolean("previewRequested"):
            candidate = dose_action(state.literal("previewTargetCompartment"),
                                    state.integer("previewTargetDoseIndex"), state.integer("previewCandidateTime"))
            result.preview_request = PreviewRequest(
                state.integer("previewRequestId"), state.integer("previewBaseScheduleVersion"),
                candidate, {name: state.literal(name) for name in PREVIEW_METADATA},
            )
        # A command exists when the enforcer raised `setNewTime` for a compartment
        active = [c for c in self.compartments if state.boolean(f"setNewTime({c})")]
        if active:
            if len(active) != 1 or not state.boolean(f"agentUpdate({active[0]})"):
                raise AsmError("Reactive/multiple commands need a separate device-control integration")
            compartment = active[0]
            result.command = Command(
                state.integer(f"commandId({compartment})"),
                state.integer(f"commandBaseScheduleVersion({compartment})"),
                dose_action(compartment, state.integer(f"targetDoseIndex({compartment})"),
                            state.integer(f"newTime({compartment})")),
                select(state.outputs, COMMAND_OUTPUTS),
            )
        return result

    def command_inputs(self, live: AsmState, command: Command) -> dict[str, str]:
        # Live-device step that applies the command: idle inputs + the enforcer's outputs
        inputs = self.initial_inputs()
        inputs["systemTime"] = live.literal("pillboxSystemTime")
        inputs.update(command.inputs)
        return inputs

    def action_inputs(self, current: AsmState, action: Action,
                      command_id: int) -> dict[str, str]:
        # Same effect as `command_inputs`, but built directly from an action: used on the twin
        parameters = DoseParameters.model_validate(action.parameters)
        compartment = parameters.compartment
        inputs = self.initial_inputs()
        inputs["systemTime"] = current.literal("pillboxSystemTime")
        inputs.update({
            f"setNewTime({compartment})": "true", f"agentUpdate({compartment})": "true",
            f"targetDoseIndex({compartment})": str(parameters.dose_index),
            f"newTime({compartment})": str(parameters.time), f"commandId({compartment})": str(command_id),
            f"commandBaseScheduleVersion({compartment})": str(self.version(current)),
        })
        return inputs

    def same_target(self, left: Action, right: Action) -> bool:
        # The enforcer may change the time (REPLACE) but never which dose is modified
        return (left.kind == right.kind and
                left.parameters["compartment"] == right.parameters["compartment"] and
                left.parameters["dose_index"] == right.parameters["dose_index"])

    def commit_applied(self, live: AsmState, command: Command) -> bool:
        # ACK: the device recorded this command id, bumped the version and holds the new time
        parameters = DoseParameters.model_validate(command.action.parameters)
        compartment = parameters.compartment
        return (live.integer(f"lastAppliedCommandId({compartment})") == command.command_id and
                self.version(live) == command.base_version + 1 and
                live.sequence(f"time_consumption({compartment})")[parameters.dose_index] == parameters.time)

    def commit_rejected(self, live: AsmState, command: Command) -> bool:
        # NACK: the device explicitly recorded this command id as rejected
        compartment = command.action.parameters["compartment"]
        return live.integer(f"lastRejectedCommandId({compartment})") == command.command_id

    def preview_inputs(self, current: AsmState, phase: str,
                       request: PreviewRequest, action: Action | None = None,
                       command_id: int = 0, goals: dict | None = None) -> dict[str, str]:
        inputs = {
            "previewBegin": "false", "previewInspect": "false", "previewFinalize": "false", "previewReset": "false",
            "previewExpectedCommandId": "0", "previewExpectedCompartment": "compartment1",
            "previewExpectedDoseIndex": "0", "previewExpectedTime": "0",
            "previewCheckGoal": "false", "previewGoalCompartment": "compartment1",
            "previewGoalDoseIndex": "0", "previewGoalLatestTime": "1439",
        }
        inputs.update(request.metadata)
        # The twin's state is passed to the coordinator under `preview*` names
        names = {"time_consumption": "previewTime_consumption", "drugIndex": "previewDrugIndex",
                 "scheduleVersion": "previewScheduleVersion", "lastAppliedCommandId": "previewLastAppliedCommandId",
                 "lastRejectedCommandId": "previewLastRejectedCommandId"}
        for key, value in current.outputs.items():
            name = key.split("(")[0]
            if name in names:
                inputs[names[name] + key[len(name):]] = value
        # Phases follow the order in which PreviewOrchestrator calls them
        if phase == "begin":
            inputs["previewBegin"] = "true"
            for compartment, row in self.config["preview_min_gap"].items():
                for other, gap in row.items():
                    inputs[f"previewMinGap({compartment},{other})"] = str(gap)
        elif phase == "inspect":
            if action is None:
                raise ValueError("Inspection requires the action just executed")
            parameters = DoseParameters.model_validate(action.parameters)
            inputs.update({"previewInspect": "true", "previewExpectedCommandId": str(command_id),
                           "previewExpectedCompartment": parameters.compartment,
                           "previewExpectedDoseIndex": str(parameters.dose_index),
                           "previewExpectedTime": str(parameters.time)})
        elif phase == "finalize":
            inputs["previewFinalize"] = "true"
            deadline = Goals.model_validate(goals or {}).preview_deadline
            if deadline is not None:
                inputs.update({"previewCheckGoal": "true", "previewGoalCompartment": deadline.compartment,
                               "previewGoalDoseIndex": str(deadline.dose_index),
                               "previewGoalLatestTime": str(deadline.latest_time)})
        else:
            raise ValueError(f"Unknown preview phase: {phase}")
        return inputs

    def preview_output(self, state: AsmState) -> PreviewResult:
        # Anything but a completed, well-formed verdict is an operational error, not a verdict
        if not state.boolean("previewCompleted") or state.boolean("previewTimedOut"):
            raise AsmError("No completed ASM preview result")
        outcome = state.literal("previewOutcome")
        if outcome not in ("PREVIEW_COMPATIBLE", "PREVIEW_CONFLICT", "PREVIEW_UNKNOWN"):
            raise AsmError("Invalid final preview outcome")
        return PreviewResult(outcome, state.integer("previewResultRequestId"),
                             state.integer("previewResultBaseVersion"),
                             {name: state.literal(name) for name in PREVIEW_FEEDBACK})
