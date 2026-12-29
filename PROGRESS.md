# verify-119 progress

Base 2cd6c70 (v1.6.3). Source: /workspace/kp-audit-151/v163-coverage.csv
Automatable items in CSV: 121 (status '미검증 - 자동 테스트 가능').

## Done before this run (HEAD 0d244e6)
F002 F003 F004 F005 F006 F007 F009 F010 F011 K11 D01 D02,
F015-F020 F022-F028, F030 F032-F038 K12, F039-F046 D04.
D03 is named in the confirm_undo docstring but has no test -> remaining.

## Remaining (78)
D03 D09 F047 F048 F049 F050 F052 F053 F054 F055 F056 F058 F059 F060 F061 F062 F063
F064 F066 F067 F068 F071 F072 F073 F074 F075 F076 F077 F078 F079 F080 F081 F082 F084
F085 F086 F088 F089 F090 F091 F092 F093 F094 F096 F099 F100 F101 F102 F103 F104 F105
F106 F107 F108 F109 F110 F112 F113 F114 F115 F116 F117 F118 F120 F121 F122 F123 F124
F125 F126 F128 F129 F131 F132 F133 F136 F141 F142

## Log
- batch 1 studio: tests/test_v164_verify_studio.py F047 F048 F049 F050 F052 F053 (6 pass)
  - bug F047 fixed 8977556 (pushHistory undefined -> blur drag not saved)
  - bug F048 fixed (overlapping overlays: repeat click cycles)
  - bug F049 fixed (estimate 30fps for 24fps source)
  - bug F050 fixed (studio export title lacks (편집))
- batch 2 viewer layout: F054 F055 F056 F058 F059 F060 in tests/test_v164_verify_viewer_layout.py
  - bug F059 fixed (viewer 80% -> 88%)
  - bug F056 fixed (panels over photo)
  - bug F058 fixed (toolbar overlap ~7px)
