# verify-119 progress

Base 2cd6c70 (v1.6.3). Source: /workspace/kp-audit-151/v163-coverage.csv
Automatable items in CSV: 121 (status '미검증 - 자동 테스트 가능').

## Done before this run (HEAD 0d244e6)
F002 F003 F004 F005 F006 F007 F009 F010 F011 K11 D01 D02,
F015-F020 F022-F028, F030 F032-F038 K12, F039-F046 D04.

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
- batch 2b: F061 F062 F063 D03(F106,F118) D09 pass; viewer_layout file 13 pass
- batch 3 shorts: F064 F066 F067 F068 pass
- batch 4 filters: F071 F072 F073 F078 F079 F082 F084 pass; bug F084 fixed (proxy badge said 720p)
- batch 5 filters: F077 F080 F081 F085 F086 F088 F089 F090 F094 pass (859f0f2)
  - bug F077 fixed d55e877 (upload inserted into grid despite active filter)
  - F080: app aborts superseded request; test strips abort signal to deliver a late response

- batch 6: F074 F075 F076 F091 F092 F093 pass (tests/test_v164_verify_people_search.py)
- batch 7: F096 F099 F100 F101 F102 F103 F104 F105 F107 F108 pass (library_trash)
  - bug F102 fixed: Ctrl+A called nonexistent syncSelectionUi -> bulk bar hidden
  - bug F108 fixed: person card right-click TypeError
- batch 8: F109 F110 F112 F113 F114 F115 F116 F117 F121 pass; F120 xfail (feature missing: no order/cover UI)
- batch 9 WIP: tests/test_v164_verify_downloads.py contains initial tests for all remaining items
  F122 F123 F124 F125 F126 F128 F129 F131 F132 F133 F136 F141 F142 (13 pass).
  - bug F125 fixed f4c0b64 (yt-dlp temp suffix shown in queue)
  - bug F133 fixed (floating-mode similar videos button visible for music)
- batch 9 strengthened: F122 F123 F124 F125 F126 verify actual downloaded/UI results (6 tests pass).
  - bug F123 fixed: '먼저 받기' and batch actions called undefined toast/refreshAll
  - bug F123 fixed: queue items added in the same second displayed in random-id order
- batch 10 strengthened: F128 F129 F131 F132 F133 pass (6 tests).
  - bug F133 root cause fixed: malformed CSS comment disabled .float-only rules
  - bug F132 fixed: failed download styling targeted unused CSS classes
- batch 11 strengthened: F136 F141 F142 pass (3 tests). F141 uses 1002 active items;
  F142 measures an actual quick-edit export.
- batch 12: K11 permanent delete/empty trash and D01 project delete confirmation added
  (tests/test_v164_verify_destructive_confirm.py, 2 pass).

## Still to write (0)
None. F120 remains xfail because the feature is missing (deferred by D08).

## Final
- Full verification run: 115 passed, 1 failed (F037), 1 xfailed in 437.77s.
  - bug F037 fixed: starting a blur stroke closed the blur panel and moved the photo mid-drag.
- Rerun after fix: whole photo edit file plus existing scheduler/download queue tests, 26 passed.
- Combined verification result: 116 passed, 1 xfailed (F120).
- Coverage: /workspace/kp-audit-151/v164-coverage.csv. 120/121 automatable items verified, 1 xfail.
