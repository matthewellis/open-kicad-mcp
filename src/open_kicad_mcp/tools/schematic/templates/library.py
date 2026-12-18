# SPDX-License-Identifier: Apache-2.0
"""The built-in sub-circuits. Topologies are standard, values and notes are our own.

A test checks every symbol, pin and footprint against the libraries of the installed KiCad.
"""

from __future__ import annotations

from pydantic import Field

from open_kicad_mcp.toolsets import Record

R_0603 = "Resistor_SMD:R_0603_1608Metric"
C_0603 = "Capacitor_SMD:C_0603_1608Metric"
C_0805 = "Capacitor_SMD:C_0805_2012Metric"
C_1206 = "Capacitor_SMD:C_1206_3216Metric"


class Component(Record):
    #: Designator inside the template.
    id: str
    lib_id: str
    value: str
    footprint: str | None = None
    notes: str = ""


class Link(Record):
    """One pin on one net; ``from`` is ``<component id>.<pin number or name>``."""

    source: str = Field(alias="from")
    net: str
    notes: str = ""


class TemplateData(Record):
    id: str
    name: str
    category: str
    description: str
    tags: list[str]
    components: list[Component]
    connections: list[Link]
    nets: list[str]
    design_notes: list[str]
    references: list[str]


def _part(
    id_: str, lib_id: str, value: str, footprint: str | None = None, notes: str = ""
) -> Component:
    return Component(id=id_, lib_id=lib_id, value=value, footprint=footprint, notes=notes)


def _r(id_: str, value: str, notes: str) -> Component:
    return _part(id_, "Device:R", value, R_0603, notes)


def _c(id_: str, value: str, notes: str, footprint: str = C_0603) -> Component:
    return _part(id_, "Device:C", value, footprint, notes)


def _net(net: str, pins: str, notes: str = "") -> list[Link]:
    return [Link.model_validate({"from": pin, "net": net, "notes": notes}) for pin in pins.split()]


def _template(
    id_: str,
    name: str,
    category: str,
    description: str,
    *,
    tags: str,
    components: list[Component],
    nets: list[list[Link]],
    design_notes: list[str],
    references: list[str],
) -> TemplateData:
    links = [link for net in nets for link in net]
    return TemplateData(
        id=id_,
        name=name,
        category=category,
        description=description,
        tags=tags.split(),
        components=components,
        connections=links,
        nets=list(dict.fromkeys(link.net for link in links)),
        design_notes=design_notes,
        references=references,
    )


TEMPLATES: tuple[TemplateData, ...] = (
    _template(
        "usb_c_5v_sink",
        "USB-C 5 V sink with USB 2.0",
        "connectivity/usb",
        "USB-C receptacle that asks any source for 5 V, with ESD protection on the data pair.",
        tags="usb usb-c type-c power connector esd sink 5v",
        components=[
            _part(
                "J1",
                "Connector:USB_C_Receptacle_USB2.0_16P",
                "USB-C",
                "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12",
                "16-pin receptacle without the SuperSpeed pairs",
            ),
            _r("R1", "5.1k", "pull-down on CC1; 1% tolerance"),
            _r("R2", "5.1k", "pull-down on CC2; 1% tolerance"),
            _part(
                "U1",
                "Power_Protection:USBLC6-2SC6",
                "USBLC6-2SC6",
                None,
                "place it next to the connector",
            ),
            _c("C1", "4.7uF", "VBUS bulk, 10 V or more", C_0805),
            _c("C2", "100nF", "VBUS bypass, 16 V or more"),
        ],
        nets=[
            _net("VUSB", "J1.A4 J1.A9 J1.B4 J1.B9 U1.5 C1.1 C2.1"),
            _net("GND", "J1.A1 J1.A12 J1.B1 J1.B12 R1.2 R2.2 U1.2 C1.2 C2.2"),
            # KiCad 9 numbers this pin S1, KiCad 10 SH.
            _net("GND", "J1.SHIELD", "or through an RC, if the enclosure is earthed"),
            _net("USB_CC1", "J1.A5 R1.1"),
            _net("USB_CC2", "J1.B5 R2.1"),
            _net("USB_DP", "J1.A6 J1.B6 U1.1 U1.6"),
            _net("USB_DN", "J1.A7 J1.B7 U1.3 U1.4"),
        ],
        design_notes=[
            (
                "Each CC pin needs its own 5.1k resistor. With one shared resistor, cables that "
                "have an e-marker chip get no power."
            ),
            "A sink may put at most 10 uF on VBUS before it limits the inrush current.",
            "The source may offer only 500 mA. Measure the CC voltage to learn if it offers more.",
            "Route USB_DP and USB_DN as a 90 ohm differential pair, through the pads of U1.",
            "SBU1 and SBU2 (A8, B8) stay open. Put no-connect flags on them.",
        ],
        references=[
            "USB Type-C Cable and Connector Specification, USB-IF: CC termination of a sink",
            "STMicroelectronics USBLC6-2 datasheet",
        ],
    ),
    _template(
        "ldo_3v3",
        "3.3 V linear regulator",
        "power/regulator",
        "Fixed 3.3 V, 1 A linear regulator of the 1117 type with its capacitors.",
        tags="ldo linear regulator 3v3 3.3v power ams1117",
        components=[
            _part("U1", "Regulator_Linear:AMS1117-3.3", "AMS1117-3.3"),
            _c("C1", "10uF", "input bulk; rate it for twice the input voltage", C_0805),
            _c("C2", "100nF", "input bypass"),
            _part(
                "C3",
                "Device:C_Polarized",
                "22uF",
                "Capacitor_Tantalum_SMD:CP_EIA-3528-21_Kemet-B",
                "output bulk, tantalum: its series resistance keeps the regulator stable",
            ),
            _c("C4", "100nF", "output bypass"),
        ],
        nets=[
            _net("VIN", "U1.3 C1.1 C2.1"),
            _net("VCC_3V3", "U1.2 C3.1 C4.1"),
            _net("GND", "U1.1 C1.2 C2.2 C3.2 C4.2"),
        ],
        design_notes=[
            "The input must stay about 1.3 V above the output: at least 4.6 V at full load.",
            (
                "The heat is (VIN - 3.3 V) x current. 5 V in and 500 mA make 0.85 W, so give the "
                "tab, which is the output, a copper area."
            ),
            (
                "Check the datasheet of the part you buy before you replace C3 by a ceramic "
                "capacitor. Not all 1117 parts are stable with one."
            ),
        ],
        references=["Advanced Monolithic Systems AMS1117 datasheet"],
    ),
    _template(
        "stm32_minimal",
        "STM32F4 minimum system",
        "mcu/stm32",
        "STM32F411 in a 48-pin package with supply capacitors, 8 MHz crystal, reset and SWD.",
        tags="stm32 stm32f4 mcu microcontroller arm cortex-m4 swd crystal hse",
        components=[
            _c("C1", "100nF", "at VDD pin 24"),
            _c("C2", "100nF", "at VDD pin 36"),
            _c("C3", "100nF", "at VDD pin 48"),
            _c("C4", "100nF", "at VBAT pin 1"),
            _c("C5", "4.7uF", "supply bulk", C_0805),
            _c("C6", "1uF", "at VDDA pin 9"),
            _c("C7", "100nF", "at VDDA pin 9"),
            _c("C8", "4.7uF", "core regulator at VCAP1; ceramic with low resistance", C_0805),
            _part(
                "Y1",
                "Device:Crystal_GND24",
                "8MHz",
                "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm",
                "10 pF load capacitance assumed",
            ),
            _c("C9", "12pF", "crystal load, C0G"),
            _c("C10", "12pF", "crystal load, C0G"),
            _r("R1", "10k", "reset pull-up, beside the weak internal one"),
            _c("C11", "100nF", "reset filter"),
            _r("R2", "10k", "BOOT0 low: start from flash"),
            _part(
                "J1",
                "Connector_Generic:Conn_01x05",
                "SWD",
                "Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical",
                "supply, SWDIO, SWCLK, reset, ground",
            ),
            _part("U1", "MCU_ST_STM32F4:STM32F411CEUx", "STM32F411CEU6"),
        ],
        nets=[
            _net("VCC_3V3", "U1.1 U1.24 U1.36 U1.48"),
            _net("VCC_3V3", "U1.9", "or through a ferrite bead, for less noise in the ADC"),
            _net("VCC_3V3", "C1.1 C2.1 C3.1 C4.1 C5.1 C6.1 C7.1 R1.1 J1.1"),
            _net("GND", "U1.8 U1.23 U1.35 U1.47 U1.49"),
            _net("GND", "C1.2 C2.2 C3.2 C4.2 C5.2 C6.2 C7.2 C8.2 C9.2 C10.2 C11.2"),
            _net("GND", "Y1.2 Y1.4 R2.2 J1.5"),
            _net("VCAP", "U1.22 C8.1", "never load this pin or drive it from outside"),
            _net("HSE_IN", "U1.5 Y1.1 C9.1"),
            _net("HSE_OUT", "U1.6 Y1.3 C10.1"),
            _net("NRST", "U1.7 R1.2 C11.1 J1.4"),
            _net("BOOT0", "U1.44 R2.1"),
            _net("SWDIO", "U1.34 J1.2"),
            _net("SWCLK", "U1.37 J1.3"),
        ],
        design_notes=[
            "Put every 100 nF capacitor right at its supply pin, with its own via to ground.",
            (
                "The load capacitors are 2 x (CL - stray). 12 pF fit a crystal with CL = 10 pF and "
                "4 pF of stray capacitance; work them out again for yours."
            ),
            "Pin 49 is the pad under the package. Tie it to the ground plane with several vias.",
            "Keep the crystal close to pins 5 and 6, with no other signal under it.",
        ],
        references=[
            "STMicroelectronics STM32F411xC/xE datasheet: power supply scheme",
            "STMicroelectronics AN4488, hardware development with STM32F4 devices",
            "STMicroelectronics AN2867, oscillator design guide",
        ],
    ),
    _template(
        "i2c_pullups",
        "I2C pull-ups",
        "connectivity/i2c",
        "Pull-up resistors for the two lines of an I2C bus.",
        tags="i2c pull-up pullup smbus bus resistor",
        components=[
            _r("R1", "4.7k", "pull-up on SDA"),
            _r("R2", "4.7k", "pull-up on SCL"),
        ],
        nets=[
            _net("SDA", "R1.2"),
            _net("SCL", "R2.2"),
            _net("VCC", "R1.1 R2.1", "the supply of the bus"),
        ],
        design_notes=[
            "Fit one pair per bus, not one per device.",
            (
                "4.7k suits 100 kHz with up to about 200 pF on the bus. At 400 kHz use 2.2k, or "
                "keep the bus below 75 pF."
            ),
            "Not below 1k at 3.3 V: a device must sink no more than 3 mA.",
        ],
        references=["NXP UM10204, I2C-bus specification and user manual: pull-up sizing"],
    ),
    _template(
        "led_indicator",
        "LED indicator",
        "misc/led",
        "LED with its series resistor, lit by a high level.",
        tags="led indicator light resistor status",
        components=[
            _r("R1", "1k", "about 1.3 mA from 3.3 V with a red LED"),
            _part("D1", "Device:LED", "red", "LED_SMD:LED_0603_1608Metric"),
        ],
        nets=[
            _net("LED_IN", "R1.1"),
            _net("LED_A", "R1.2 D1.2"),
            _net("GND", "D1.1"),
        ],
        design_notes=[
            (
                "R = (supply voltage - LED voltage) / current. A red LED drops about 2 V, a blue "
                "or white one about 3 V, which leaves too little at 3.3 V."
            ),
            "Check that the pin which drives LED_IN can supply the current.",
        ],
        references=["Datasheet of the LED: forward voltage and current"],
    ),
    _template(
        "buck_converter",
        "Buck converter, 3.3 V",
        "power/switching",
        "Synchronous step-down regulator for 3 A, set to 3.3 V from a higher supply up to 28 V.",
        tags="buck step-down switching regulator converter smps dc-dc power tps54302",
        components=[
            _part("U1", "Regulator_Switching:TPS54302", "TPS54302"),
            _c("C1", "10uF", "input, 35 V or more, right at VIN and GND", C_1206),
            _c("C2", "100nF", "input bypass, 50 V"),
            _c("C3", "100nF", "bootstrap, between BOOT and SW"),
            _part(
                "L1",
                "Device:L",
                "10uH",
                "Inductor_SMD:L_Bourns_SRN6045TA",
                "check that its saturation current is above your peak current",
            ),
            _c("C4", "22uF", "output, 10 V or more", C_1206),
            _c("C5", "22uF", "output, 10 V or more", C_1206),
            _r("R1", "100k", "feedback divider, upper; 1%"),
            _r("R2", "22.1k", "feedback divider, lower; 1%"),
        ],
        nets=[
            _net("VIN", "U1.3 C1.1 C2.1"),
            _net("GND", "U1.1 C1.2 C2.2 C4.2 C5.2 R2.2"),
            _net("SW", "U1.2 C3.2 L1.1", "keep this copper small: it switches fast"),
            _net("BOOT", "U1.6 C3.1"),
            _net("VOUT", "L1.2 C4.1 C5.1 R1.1"),
            _net("FB", "U1.4 R1.2 R2.1", "route it away from SW and L1"),
        ],
        design_notes=[
            "VOUT = 0.596 V x (1 + R1 / R2). 100k and 22.1k give 3.29 V.",
            (
                "EN (pin 5) is left open, which turns the converter on. A divider from VIN there "
                "sets the voltage at which it starts."
            ),
            "The loop of C1, VIN and GND must be as short as the parts allow.",
            (
                "Other output voltages need another inductor and output capacitance; see the table "
                "in the datasheet."
            ),
        ],
        references=["Texas Instruments TPS54302 datasheet: typical application"],
    ),
)

BY_ID = {template.id: template for template in TEMPLATES}
