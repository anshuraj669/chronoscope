"""Chronoscope: prove a QNX 8.0 real-time design meets its deadlines.

Pipeline: tasks.yaml -> response-time analysis -> generated QNX C program ->
run on target under tracelogger -> parse kernel trace -> predicted vs measured.
"""

__version__ = "0.4.0"
