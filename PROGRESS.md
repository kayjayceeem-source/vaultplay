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
- batch 2b: F061 F062 F063 D03(F106,F118) D09 pass; viewer_layout file 13 pass
- batch 3 shorts: F064 F066 F067 F068 pass
- batch 4 filters: F071 F072 F073 F078 F079 F082 F084 pass; bug F084 fixed (proxy badge said 720p)
- batch 5 filters: F077 F080 F081 F085 F086 F088 F089 F090 F094 pass (859f0f2)
  - bug F077 fixed d55e877 (upload inserted into grid despite active filter)
  - F080: app aborts superseded request; test strips abort signal to deliver a late response

## Still to write (39)
F074 F075 F076 F091 F092 F093 F096 F099 F100 F101 F102 F103 F104 F105 F107 F108 F109 F110 F112 F113 F114 F115 F116 F117 F120 F121 F122 F123 F124 F125 F126 F128 F129 F131 F132 F133 F136 F141 F142
- batch 6: F074 F075 F076 F091 F092 F093 pass (tests/test_v164_verify_people_search.py)
- batch 7: F096 F099 F100 F101 F102 F103 F104 F105 F107 F108 pass (library_trash)
  - bug F102 fixed: Ctrl+A called nonexistent syncSelectionUi -> bulk bar hidden
  - bug F108 fixed: person card right-click TypeError
- batch 8: F109 F110 F112 F113 F114 F115 F116 F117 F121 pass; F120 xfail (feature missing: no order/cover UI)
- batch 9 WIP: tests/test_v164_verify_downloads.py contains initial tests for all remaining items
  F122 F123 F124 F125 F126 F128 F129 F131 F132 F133 F136 F141 F142 (13 pass).
  - bug F125 fixed f4c0b64 (yt-dlp temp suffix shown in queue)
  - bug F133 fixed (floating-mode similar videos button visible for music)
  - still to strengthen against original findings: F122 (taskbar), F123 (actual start),
    F124 (saved media), F126 (concurrency), F128 (taskbar progress), F129 (position),
    F131 (submit), F132 (separate display), F133 (floating mode), F136 (page check),
    F141 (real duplicates/index), F142 (actual edit duration).
- batch 9 strengthened: F122 F123 F124 F125 F126 verify actual downloaded/UI results (6 tests pass).
  - bug F123 fixed: '먼저 받기' and batch actions called undefined toast/refreshAll
  - bug F123 fixed: queue items added in the same second displayed in random-id order
- batch 10 strengthened: F128 F129 F131 F132 F133 pass (6 tests).
  - bug F133 root cause fixed: malformed CSS comment disabled .float-only rules
  - bug F132 fixed: failed download styling targeted unused CSS classes
- batch 11 strengthened: F136 F141 F142 pass (3 tests). F141 uses 1002 active items;
  F142 measures an actual quick-edit export.
