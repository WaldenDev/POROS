"""Small-turn execution policy and analysis contract, without model or I/O dependencies."""

from dataclasses import dataclass
import re

from poros_api.knowledge.atlas_contracts import AtlasRequest


class ActionContractError(ValueError):
    pass


@dataclass
class ExplorationTurn:
    acquisitions: int = 0
    rejections: int = 0

    def snapshot(self):
        return {"acquisitions": self.acquisitions, "rejections": self.rejections}

    @classmethod
    def restore(cls, value, history):
        if value:
            return cls(acquisitions=value.get("acquisitions", 0), rejections=value.get("rejections", 0))
        return cls(acquisitions=sum(h.get("tool") in {"search", "expand"} for h in history))

    def available(self, tools, analyzed, read_limit):
        if analyzed or self.rejections >= 2:
            return {"finish": tools["finish"]}
        result = dict(tools)
        if self.acquisitions >= 2:
            result.pop("search", None)
            result.pop("expand", None)
        if read_limit == 0:
            result.pop("analyze", None)
        elif "analyze" in result:
            result["analyze"] = {**result["analyze"], "max_repositories": read_limit if read_limit is not None else 2}
        return result

    def validate_correction(self, arguments, has_results):
        if not self.acquisitions:
            return
        correction = arguments.get("correction") or {}
        if not isinstance(correction, dict):
            raise ActionContractError("correction must be an object containing kind and reason.")
        kind, reason = correction.get("kind"), correction.get("reason")
        if kind not in {"empty", "off_topic"} or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300:
            raise ActionContractError("One correction is allowed only for empty/off_topic results; supply correction={kind,reason}. Otherwise deliver current results.")
        if kind == "empty" and has_results:
            raise ActionContractError("Results are nonempty. Do not call them empty; deliver or explain the concrete relevance mismatch with off_topic.")


def prepare_analysis(arguments, visible_names, known_names, read_limit):
    request = AtlasRequest.model_validate(arguments)
    canonical = {name.casefold(): name for name in visible_names}
    targets = []
    for name in request.repositories:
        if name.casefold() not in canonical:
            raise ActionContractError("Choose analysis targets from the current or proposed visible selection.")
        name = canonical[name.casefold()]
        if name not in targets:
            targets.append(name)
    limit = read_limit if read_limit is not None else 2
    if len(targets) > limit:
        raise ActionContractError(f"Select at most {limit} analysis targets explicitly; none were analyzed or truncated.")
    # Repository identities in the focus must not contradict the executable target list.
    other = [name for name in known_names if name.casefold() not in {n.casefold() for n in targets}
             and re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w./-])", request.query, re.I)]
    if other:
        raise ActionContractError("Analysis focus names projects outside repositories. Use query only for the capability to inspect and align repositories explicitly.")
    return request.model_copy(update={"repositories": targets})
