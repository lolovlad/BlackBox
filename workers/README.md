# Workers

Protocol-specific device agents live here. `simulator` produces deterministic
analog/discrete samples for CI and lab runs; `modbus_rtu` reads a minimalmodbus
instrument and `modbus_tcp` reads the same map over the Modbus TCP MBAP
protocol. Both use the same register/heartbeat/command protocol, send batches
to Hub and never write telemetry storage or receive a Docker socket.

`services/scada_gateway` is not a device worker. It serves the latest raw
register image from Hub to SCADA over Modbus TCP and does not open a serial port.
