"""Receptionist package. onnxruntime (the Silero VAD speech detector, used in agent.py) sends telemetry to Microsoft
1DS (mobile.events.data.microsoft.com:443) on its own at startup: measured with strace, two outbound connections when
the agent starts. Caller voice and call content must not leave the host except to the conversation vendors, so the
telemetry is switched off here, before any module of the package imports onnxruntime. Calling
onnxruntime.disable_telemetry_events() after the import is not enough (measured: one connection remains); the
environment variable set before the import gives zero connections. The value is always assigned, not defaulted:
ORT_DISABLE_TELEMETRY=0 in the launch environment does not bring the telemetry back."""
import os

os.environ["ORT_DISABLE_TELEMETRY"] = "1"
