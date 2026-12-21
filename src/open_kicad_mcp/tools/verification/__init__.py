# SPDX-License-Identifier: Apache-2.0
"""Tool domain: verification. Spec: docs/spec/01-tools/verification.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from .clearance import CheckClearanceInput, CheckClearanceOutput, check_clearance
from .custom import (
    GetCustomRulesInput,
    GetCustomRulesOutput,
    SetCustomRulesInput,
    SetCustomRulesOutput,
    get_custom_rules,
    set_custom_rules,
)
from .drc import (
    DrcOutput,
    GetDrcViolationsInput,
    GetDrcViolationsOutput,
    RunDrcInput,
    get_drc_violations,
    run_drc,
)
from .drc_marker import InjectDrcMarkerInput, InjectDrcMarkerOutput, inject_drc_marker
from .erc import RunErcInput, RunErcOutput, run_erc
from .manage_exclusions import (
    ManageExclusionsInput,
    ManageExclusionsOutput,
    manage_exclusions,
)
from .pcb_file import ValidatePcbFileInput, ValidatePcbFileOutput, validate_pcb_file
from .readiness import (
    CheckPcbReadinessInput,
    CheckPcbReadinessOutput,
    check_pcb_readiness,
)
from .rules import (
    SetLayerConstraintsInput,
    SetLayerConstraintsOutput,
    SetVoltageClearanceRulesInput,
    SetVoltageClearanceRulesOutput,
    set_layer_constraints,
    set_voltage_clearance_rules,
)
from .settings import (
    GetCheckSettingsInput,
    GetCheckSettingsOutput,
    GetDesignRulesInput,
    GetDesignRulesOutput,
    GetPredefinedSizesInput,
    PredefinedSizesOutput,
    SetCheckSettingsInput,
    SetCheckSettingsOutput,
    SetDesignRulesInput,
    SetDesignRulesOutput,
    SetPredefinedSizesInput,
    SetPredefinedSizesOutput,
    get_check_settings,
    get_design_rules,
    get_predefined_sizes,
    set_check_settings,
    set_design_rules,
    set_predefined_sizes,
)
from .validate import (
    ValidateLibraryInput,
    ValidateLibraryOutput,
    ValidateSchematicInput,
    ValidateSchematicOutput,
    validate_schematic_file,
    validate_symbol_library_file,
)
from .via_audit import AuditViaNetsInput, AuditViaNetsOutput, audit_via_nets

TOOLSETS: list[Toolset] = [
    Toolset(
        name="verification",
        domain="verification",
        description="Check designs with KiCad's own rules, and check files for damage.",
        tools=(
            ToolSpec(
                name="run_erc",
                description="Run KiCad's electrical rules check on a whole saved design and "
                "return its violations with corrected positions. Can also judge the project's "
                "ERC exclusions.",
                input=RunErcInput,
                output=RunErcOutput,
                handler=run_erc,
            ),
            ToolSpec(
                name="run_drc",
                description="Run KiCad's design rules check on a board, with unconnected items "
                "and schematic parity. A board open in KiCad is checked with its unsaved changes. "
                "It never calls a board clean when something was left unchecked; the warnings "
                "say what.",
                input=RunDrcInput,
                output=DrcOutput,
                handler=run_drc,
                read_only=False,
            ),
            ToolSpec(
                name="get_drc_violations",
                description="List DRC violations with filters, from a new run or from an "
                "output file of "
                "run_drc that still fits the board.",
                input=GetDrcViolationsInput,
                output=GetDrcViolationsOutput,
                handler=get_drc_violations,
            ),
            ToolSpec(
                name="set_design_rules",
                description="Set the board-wide minimum clearances, widths and holes of a project.",
                input=SetDesignRulesInput,
                output=SetDesignRulesOutput,
                handler=set_design_rules,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="get_design_rules",
                description="Read the board-wide minimum clearances, widths and holes of a "
                "project.",
                input=GetDesignRulesInput,
                output=GetDesignRulesOutput,
                handler=get_design_rules,
            ),
            ToolSpec(
                name="set_predefined_sizes",
                description="Set the track widths, via sizes and differential pair sizes that "
                "KiCad's "
                "PCB editor offers.",
                input=SetPredefinedSizesInput,
                output=SetPredefinedSizesOutput,
                handler=set_predefined_sizes,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="get_predefined_sizes",
                description="Read the track widths, via sizes and differential pair sizes that "
                "KiCad's "
                "PCB editor offers.",
                input=GetPredefinedSizesInput,
                output=PredefinedSizesOutput,
                handler=get_predefined_sizes,
            ),
            ToolSpec(
                name="set_layer_constraints",
                description="Set minimum clearance, track width, via size or hole size for one "
                "copper "
                "layer, as custom rules that KiCad's DRC checks.",
                input=SetLayerConstraintsInput,
                output=SetLayerConstraintsOutput,
                handler=set_layer_constraints,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="set_voltage_clearance_rules",
                description="Write clearance and creepage rules between net classes from their "
                "voltages "
                "and a spacing table.",
                input=SetVoltageClearanceRulesInput,
                output=SetVoltageClearanceRulesOutput,
                handler=set_voltage_clearance_rules,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="get_check_settings",
                description="Read the severity of every ERC or DRC check of a project, and the "
                "ERC pin "
                "conflict map.",
                input=GetCheckSettingsInput,
                output=GetCheckSettingsOutput,
                handler=get_check_settings,
            ),
            ToolSpec(
                name="set_check_settings",
                description="Change the severity of ERC or DRC checks, or the ERC pin conflict "
                "map. "
                "Ignored checks are no longer made.",
                input=SetCheckSettingsInput,
                output=SetCheckSettingsOutput,
                handler=set_check_settings,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="manage_exclusions",
                description="Exclude single ERC or DRC violations with a reason, change or remove "
                "exclusions, or ignore a whole rule.",
                input=ManageExclusionsInput,
                output=ManageExclusionsOutput,
                handler=manage_exclusions,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="get_custom_rules",
                description="Read a board's custom design rules, with the line and column of "
                "anything "
                "that makes KiCad ignore the file.",
                input=GetCustomRulesInput,
                output=GetCustomRulesOutput,
                handler=get_custom_rules,
            ),
            ToolSpec(
                name="set_custom_rules",
                description="Add, replace or delete custom design rules in KiCad's full rules "
                "language. "
                "Comments and other rules are kept, and KiCad tries the file before it is "
                "written.",
                input=SetCustomRulesInput,
                output=SetCustomRulesOutput,
                handler=set_custom_rules,
                mode_class="write",
                access="write-project-file",
                destructive=True,
            ),
            ToolSpec(
                name="check_clearance",
                description="Measure the space between two footprints or the real gap between two "
                "pieces of copper, and say which setting decides what is required.",
                input=CheckClearanceInput,
                output=CheckClearanceOutput,
                handler=check_clearance,
            ),
            ToolSpec(
                name="audit_via_nets",
                description="Find vias that changed net, moved, appeared or vanished since an "
                "earlier board file or git revision.",
                input=AuditViaNetsInput,
                output=AuditViaNetsOutput,
                handler=audit_via_nets,
            ),
            ToolSpec(
                name="check_pcb_readiness",
                description="Say whether a board is ready for fabrication, from ERC, DRC, parity, "
                "outline and zone fills. Anything that could not be checked makes it INCOMPLETE.",
                input=CheckPcbReadinessInput,
                output=CheckPcbReadinessOutput,
                handler=check_pcb_readiness,
            ),
            ToolSpec(
                name="validate_pcb_file",
                description="Check one board or footprint file for damage, with the line and "
                "column of every fault, and write a repaired copy on request.",
                input=ValidatePcbFileInput,
                output=ValidatePcbFileOutput,
                handler=validate_pcb_file,
                mode_class="export",
                access="write-file",
            ),
            ToolSpec(
                name="inject_drc_marker",
                description="Put a custom DRC marker in KiCad's open PCB editor, so a finding "
                "shows in its DRC list and on the board. Needs KiCad 10 with the board open.",
                input=InjectDrcMarkerInput,
                output=InjectDrcMarkerOutput,
                handler=inject_drc_marker,
                mode_class="write",
                access="write-live",
                idempotent=False,
            ),
            ToolSpec(
                name="validate_schematic_file",
                description="Check one schematic file for damage, with the line and column of "
                "every fault, and let KiCad load a copy of it.",
                input=ValidateSchematicInput,
                output=ValidateSchematicOutput,
                handler=validate_schematic_file,
                aliases=("validate_schematic",),
            ),
            ToolSpec(
                name="validate_symbol_library_file",
                description="Check one symbol library file for damage, with the line and column "
                "of every fault, and let KiCad load a copy of it.",
                input=ValidateLibraryInput,
                output=ValidateLibraryOutput,
                handler=validate_symbol_library_file,
                aliases=("validate_symbol_library",),
            ),
        ),
    )
]
