"""System info, Korean patch notes, and OS-portable vault unlock endpoints."""

from __future__ import annotations

import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import __version__
from .auth import AuthenticatedUser, _client_ip, require_user
from .config import APP_NAME
from .crypto import VaultCryptoError, unwrap_master_key
from .editor import detect_nvenc_available
from .routes_media_helpers import NO_STORE_HEADERS

router = APIRouter(prefix="/api/system", tags=["system"])

# In-memory sliding-window rate limiter for POST /api/system/unlock (5 tries / 60s per IP).
_UNLOCK_LOCK = threading.Lock()
_UNLOCK_ATTEMPTS: dict[str, list[float]] = {}
_UNLOCK_MAX_ATTEMPTS = 5
_UNLOCK_WINDOW_SEC = 60.0
_UNLOCK_MAX_TRACKED_IPS = 2048

# 60-second TTL cache for expensive static system probes (yt-dlp version, NVENC availability).
_SYSINFO_CACHE_LOCK = threading.Lock()
_SYSINFO_CACHE_TTL_SEC = 60.0
_SYSINFO_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}


def invalidate_system_info_cache() -> None:
    """Clear cached /api/system/info probes (called after yt-dlp update or admin runtime changes)."""
    with _SYSINFO_CACHE_LOCK:
        _SYSINFO_CACHE.clear()

PATCH_NOTES: list[dict[str, Any]] = [
    {
        "version": "1.9.1",
        "date": "2027-01-02",
        "title": "휴대폰 편집실 화면 · 오버레이 아이콘 수정",
        "items": [
            "휴대폰 편집실의 상단 버튼을 한 줄로 줄이고, 나머지 기능은 더보기 메뉴에 모았습니다.",
            "하단 도구를 좌우로 넘겨 보는 한 줄로 바꾸고 미리보기 화면을 넓혔습니다.",
            "오버레이 버튼의 아이콘이 깨져 보이던 문제를 고쳤습니다.",
            "관리자 API에서 서버 오류가 발생해도 응답이 캐시에 저장되지 않도록 고쳤습니다.",
            "수동 화면 검사기를 운영 환경과 분리하고, 배포 패키지에서 테스트 전용 파일을 제외했습니다.",
        ],
    },
    {
        "version": "1.9.0",
        "date": "2027-01-02",
        "title": "편집실 기능 묶음 · 크로마키 · 레이아웃 · 펜 · 템플릿 · 전환",
        "items": [
            "통합 오버레이 메뉴, 비디오 오버레이+크로마키, PiP/좌우·상하 분할 레이아웃, 프레임 펜 그리기 도구를 추가했습니다.",
            "개인 미디어 정보를 제외한 JSON 템플릿 내보내기·가져오기, 오버레이 페이드·애니메이션, 시간 조절 전환을 지원합니다.",
            "빠른 보기 인접(±1) 미리 불러오기, 모션 UI 킷 0.5.0을 적용했습니다.",
            "휴대폰 '편집' 배지 잘림과 시트/확인 창 겹침을 고치고, 읽기 전용 건수 확인 API와 단독 실행 배포 도구를 반영했습니다.",
        ],
    },
    {
        "version": "1.8.0",
        "date": "2027-01-01",
        "title": "KeepPlay v1.8.0 전체 리팩터링 · 성능 · 보안 강화",
        "items": [
            "첫 화면 스크립트 절반 절감(지연 로딩), 유휴 DB 조회 0건, 목록·편집실 응답 2배 이상 단축",
            "편집실 PNG 오버레이 암호화, 계정+IP 점진 로그인 잠금, 무음 분석 대기열 상한 적용",
            "다운로드 전체 취소·프레임/댓글 삭제 확인창, 키보드 포커스 링, 모바일 편집실 높이 보강",
            "내부 모듈 구조 정리 및 체크섬 검증·안전 롤백 배포 도구 통합",
        ],
    },
    {
        "version": "1.7.3",
        "date": "2026-12-31",
        "title": "다운로드 제한 대응, 화면 개선, 편집 기능 추가",
        "items": [
            "YouTube가 다운로드를 제한하면 모든 YouTube 다운로드가 함께 기다렸다가 자동으로 다시 시작합니다.",
            "빠른 다운로드의 기본 화질이 최고 화질로 바뀌었고, 쿠키 파일은 앱 어디에나 끌어다 놓거나 내용을 붙여넣어 저장할 수 있습니다.",
            "휴대폰 하단 메뉴와 큰 화면, 편집실의 화면 구성을 더 편하게 다듬었습니다.",
            "편집실에서 화면 채우기, 확대·이동 효과, 배경음악 자동 조절, 소리 정리, 정지 화면, 이모지 스티커를 사용할 수 있습니다."
        ]
    },
    {
        "version": "1.7.2.1",
        "date": "2026-12-31",
        "title": "실시간 연결 유지 수정",
        "items": [
            "다른 사용자의 다운로드나 저장 작업이 계속되어도 실시간 연결이 끊기지 않고 유지됩니다.",
        ],
    },
    {
        "version": "1.7.2",
        "date": "2026-12-31",
        "title": "보관함 빠른 첫 화면 · 바뀐 것만 바로 반영 · 다운로드 화면 수정",
        "items": [
            "보관함은 첫 화면을 먼저 보여주고, 스크롤하면 다음 항목을 이어서 불러옵니다. 받은 영상 정리는 별도 프로세스에서 처리해 다운로드 중에도 빠르게 열립니다.",
            "다운로드 진행, 새 영상, 삭제, 작업 완료는 서버가 바로 알려 주고 바뀐 카드만 고칩니다. 썸네일은 계정별로 저장되며 로그아웃하거나 계정을 바꾸면 지워집니다.",
            "인스타그램 프로필 링크를 넣으면 게시물 영상을 모아 받고, 다시 넣으면 새 게시물만 받습니다. 저장된 쿠키는 필요할 때 자동으로 씁니다.",
            "다운로드 대기열·진행 링·묶음 그룹 펼치기와 업데이트 버튼 오류를 고쳤습니다. 압축한 영상의 안내가 반복되지 않고, 압축에 실패하면 실패했다고 알려 줍니다.",
        ],
    },
    {
        "version": "1.7.1",
        "date": "2026-12-30",
        "title": "인물 추천 저장 · 백그라운드 고속화 · 스마트 컷/스마트 렌더 · 쇼츠 개선",
        "items": [
            "인물 대표값과 합치기 추천을 미리 저장해 인물 화면이 바로 열리며, 얼굴 3개 이상인 인물만 표시합니다. 영상 얼굴 찾기는 원본 화질에서 주인공만 뽑고, 재스캔 시 기존 이름을 다시 연결합니다.",
            "빠른 편집과 편집실 자르기 내보내기에 스마트 컷·스마트 렌더를 기본 적용해, 바뀌지 않은 구간은 다시 압축하지 않고 그대로 복사해 훨씬 빠르게 끝납니다.",
            "백그라운드 작업(얼굴, 필름스트립, 키프레임, 파형, 프록시, 움직이는 썸네일 등)의 병목을 고치고, 동시 실행 수를 실시간 자동 조절해 화면 반응은 지키면서 밀린 일을 빠르게 끝냅니다.",
            "인물·보관함 불러오기 오류, 빠른 편집 미리보기 비율, 쇼츠 크게 보기·제목/날짜·메모 버튼·재생 막대 여백과 다운로드 재시도 검증을 함께 반영했습니다.",
        ],
    },
    {
        "version": "1.7.0",
        "date": "2026-12-29",
        "title": "새 쇼츠·편집 화면 · 더 적은 클릭 · 여러 오류 수정",
        "items": [
            "다운로드 화면에 링크를 붙여 넣으면 기본 화질로 바로 받기 시작합니다. 알림의 '화질 변경'으로 화질을 바꿀 수 있습니다.",
            "사진이나 영상을 보는 화면에서 '컬렉션에 추가'를 누르면 컬렉션을 고르거나 새로 만들 수 있습니다.",
            "이름 없는 얼굴 아래 '이름 추가'에 이름을 적고 Enter를 누르면 이름이 붙습니다.",
            "빠른 편집 화면을 단순하게 정리하고, 사진 보기·편집·편집실·다운로드에서 생기던 여러 오류를 고쳤습니다.",
        ],
    },
    {
        "version": "1.6.3.1",
        "date": "2026-12-29",
        "title": "계정 전환 후 사진 보기 · 쇼츠 재생 수정",
        "items": [
            "다른 계정으로 로그인한 뒤 사진을 열면 사진이 보이지 않던 문제를 고쳤습니다.",
            "계정을 전환한 뒤에도 새로고침 없이 쇼츠와 영상이 바로 재생됩니다.",
            "로그아웃하면 이전 계정의 쇼츠 제목과 재생 정보도 함께 지워집니다.",
            "계정을 전환해도 이전 계정의 사진과 영상은 새 계정에 보이지 않습니다."
        ]
    },
    {
        "version": "1.6.3",
        "date": "2026-12-29",
        "title": "계정 전환 개인정보 보호 · 용량 예상치 개선 · 자동 테스트 강화",
        "items": [
            "계정을 전환할 때 이전 계정의 썸네일이 보이던 문제를 고쳤습니다.",
            "영상을 압축하기 전에 예상 용량을 미리 확인할 수 있습니다.",
            "버튼과 주요 작업의 자동 테스트를 늘렸고, 이를 통해 찾은 쇼츠 즐겨찾기 오류와 얼굴 인식이 겹칠 때 생기는 오류를 고쳤습니다.",
            "휴지통 복원, 저장 공간 제한, 여러 탭에서의 화면 동작을 개선해 더 안정적으로 사용할 수 있습니다.",
        ],
    },
    {
        "version": "1.6.2",
        "date": "2026-12-29",
        "title": "검색 0건 표시 · 휴지통 파일 다시 올리기 · 빠른 편집 자르기",
        "items": [
            "검색 결과가 없으면 '결과 없음'을 보여 줍니다. 휴지통에 있는 파일을 다시 올리면 복원하고 알려 줍니다.",
            "빠른 편집의 자르기 손잡이를 처음에도 잡을 수 있게 했고, 미니 편집은 누르는 즉시 열립니다.",
            "쇼츠가 1개뿐이면 휠을 돌려도 처음부터 다시 재생하지 않습니다. 밝은 테마의 검색창 안내 문구와 개수 글자를 더 진하게 했습니다.",
            "대표 프레임 변경과 편집 덮어쓰기가 다른 항목과 함께 쓰는 썸네일·미리보기를 지우지 않습니다. 화면을 옮기면 용량 줄이기 창을 닫습니다.",
        ],
    },
    {
        "version": "1.6.1",
        "date": "2026-12-29",
        "title": "편집 결과와 미리보기 일치 · 검색 정확도 · 용량 줄이기 · 빠른 편집 타임라인 확대와 눈금",
        "items": [
            "빠른 편집에서 회전 후 자르기, '원본 보기', 검은 띠 자동 제거, 타임라인 휠 확대와 시간 눈금을 더했습니다.",
            "'용량 줄이기'로 해상도는 그대로 두고 용량만 줄입니다. 실행 전에 예상 크기를 보여 주고, 기본은 사본 저장입니다.",
            "빠른 편집으로 커진 편집본을 찾아 한 번에 줄입니다. 덮어쓰기는 확인한 뒤에만 진행합니다.",
            "검색은 없는 단어에 '결과 없음'을 보여 주고, 밝은 테마 대비와 다운로드 일시정지·재개를 고쳤습니다.",
        ],
    },
    {
        "version": "1.6.0",
        "date": "2026-12-28",
        "title": "안정성·편집 화질/용량 최적화·그리드/로컬 날짜 수정·YouTube 카나리 재개·전용 쇼츠 뷰",
        "items": [
            "SQLite POSIX 락 안전성 수정(F012), 인물 초기화 단일 트랜잭션 원자화(F013), face_scanned_at 마이그레이션 백필(F014)",
            "영상 빠른 편집/편집실 비트레이트 상한(원본×픽셀비×1.1)·CRF 20/NVENC VBR·B-frame 복원으로 쇼츠 크롭 용량 폭증 해결(-74.6%) 및 단순 자르기 기본 무손실 컷 + 붕괴 시 자동 재인코딩 폴백",
            "보관함 그리드 1~2개 날짜 그룹 가로 늘림 수정(F097/F098) 및 UTC 타임스탬프 로컬 시간대 날짜 그룹핑·필터(F069/F070)",
            "YouTube 429 쿨다운 중 재개/먼저 받기 카나리 즉시 승격, 휴식 카운트다운, 적응형 폴링(숨김 탭 0건) 및 INFO 로그",
            "편집실 구간 블러 전용 타임라인 트랙(F047), 전용 쇼츠 뷰, 필터 즉시 적용·활성 칩, 공용 확인 다이얼로그·Undo 토스트·Esc/뒤로가기 스택, 대량 컬렉션/휴지통 단일 트랜잭션 API",
            "라이트/다크 테마 절충안(F134) 및 data-testid 기반 Playwright 라이브 자동 점검 스위트(tests/live_check/) 추가",
        ],
    },
    {
        "version": "1.5.1",
        "date": "2026-12-28",
        "title": "원본 다중 구간 얼굴 스캔 · 1,000+ 배치 그룹 & 대기열 다운로드 · QuickView 인물 탐색",
        "items": [
            "영상 원본 다중 구간(5~6개 지점) RAM 키프레임 얼굴 스캔 및 동일 영상 내 중복 얼굴 자동 정리(최고 품질 1장 유지)",
            "얼굴 품질 3중 필터 적용(최소 48px · 프레임 면적 비율 기본 0.5% 프리셋 0.3%/0.5%/1.0% · 선명도 컷오프) 및 최고 품질 대표 썸네일 자동 선택",
            "인물 탭 그리드 확대(여유 있는 116px Quiet Glass 아바타) · 미스캔 영속 기록(face_scanned_at) · 계정별 인물 초기화 후 재스캔",
            "TikTok /@username·채널·재생목록 1,000+ 대응 비차단 배치 그룹 다운로드(접이식 카드·상태 필터·50개 페이지네이션) 및 다운로드 대기열·먼저 받기(우선순위)",
            "QuickView 파일 정보 인물 초상화 확대(92px)·클릭 시 해당 인물 미디어 바로 열기·OCR 버튼 하단 여백 보강 및 재생 중 컨트롤 호버 유지·모션 축소 대응",
            "보관함 중복 체크(중복 파일 2단계 정밀 감지 · 88% Quiet Glass 비교/휴지통 정리) 및 다운로드 전 [video_id] 사전 중복 방지",
            "YouTube 4K AV1 403 오류 수정: yt-dlp 실행 시 Node/Deno JS 런타임(--js-runtimes) 자동 연결 및 업데이터 yt-dlp[default] 적용",
        ],
    },
    {
        "version": "1.5.0",
        "date": "2026-12-28",
        "title": "Quiet Glass 공통 UI 라이브러리(70/30) · QuickView 반응형 컨트롤 · RAM 캐시 512 MiB · 성능 우선 모듈화",
        "items": [
            "KeepPlay와 향후 서비스(log-freely 등)에서 그대로 재사용할 수 있는 독립 공통 UI 라이브러리(app/static/ui-kit/)를 구축하고 전 화면을 1패스로 이전했습니다.",
            "70% 깔끔한 미니멀 + 30% 은은한 Liquid Glass 원칙을 적용해 사이드바·상단바·팝오버·하단 일괄 작업 바·QuickView 컨트롤에만 반투명 유리 질감을 주고, 미디어 카드와 그리드는 선명하게 유지했습니다.",
            "반응형 반투명과 아이콘 전용 버튼의 은은한 백라이트 광택·제자리 opacity 설명 툴팁을 모든 버튼에 통일하고, 하드코딩된 개별 버튼과 옛 중복 스타일을 모두 제거했습니다.",
            "휴지통 비우기 확인창과 패치노트를 포함한 모든 팝오버·확인창을 하나의 Floating Glass 다이얼로그로 통일하고, 휴지통 확인창에 '취소' 버튼을 복구했습니다.",
            "QuickView 영상 재생 중 마우스를 가만히 두면 순수 영상만 보이고, 하단 컨트롤 영역으로 마우스를 옮길 때만 슬라이드 없이 제자리 opacity로 컨트롤 바가 부드럽게 나타납니다.",
            "브라우저 메모리 프록시 캐시 상한을 기기 RAM에 맞춰 256 MiB(4 GB 이하) ~ 512 MiB(8 GB 이상)로 넉넉히 높였으며, 표준 H.264 8-bit 하드웨어 디코딩 감지 및 소프트웨어 렌더링/디코딩 자동 폴백을 적용했습니다.",
            "편집실 사이드바 배지가 클립 수가 아닌 실제 프로젝트 개수를 표시하도록 수정하고, 대형 백엔드 모듈 4종(downloader·routes_media·studio_render·editor)을 성능 저하 없이 깔끔히 분리했습니다.",
            "기존·신규 누락 항목 이벤트 기반 자동 AI·인물 스캔 이어달리기: 볼트 시작·잠금 해제, 업로드·편집, AI 설정 변경 때만 깨어나 10개씩 남은 항목이 없을 때까지 처리한 뒤 완전히 쉽니다.",
            "인물 화면의 '같은 사람인가요?' 얼굴 사진을 크게 키우고, 카드나 얼굴을 누르면 두 사람의 큰 얼굴과 각자의 사진·영상 목록을 나란히 보여 주는 비교 창에서 바로 '같은 사람 (병합)' 또는 '다른 사람'을 고를 수 있습니다.",
        ],
    },
    {
        "version": "1.4.0",
        "date": "2026-12-28",
        "title": "외부망 네이티브급 반응성 · 단일 패스 사전 처리 · 편집 버그 3종 수정",
        "items": [
            "영상 업로드·다운로드 직후 서버가 RAM에서 딱 한 번만 복호화해 720p 프록시, 암호화 필름스트립(길이에 따라 최대 36프레임), 오디오 파형, 키프레임을 미리 준비합니다. 편집을 열 때 기다림이 사라지며, 일이 없을 때는 0% 유휴 상태를 유지합니다.",
            "짧거나 중간 길이의 프록시 영상은 현재 재생이 준비된 뒤 브라우저 메모리에만 임시 보관(최대 150 MiB, 디스크 저장 없음, 로그아웃 시 즉시 삭제)되어, 재진입·반복 탐색·빠른 편집 진입이 즉시 반응합니다.",
            "빠른 편집과 편집실 타임라인을 끌 때 화면 조작(60fps)과 실제 영상 탐색을 분리해 지연이 사라졌고, 아직 받지 않은 구간은 필름스트립 미리보기를 바로 보여 줍니다.",
            "빠른 편집으로 영상을 자를 때 앞 1초가 멈추던 문제를 해결했습니다(오디오·영상 타임스탬프를 0.000초에 맞춰 재정렬, 정확 자르기 기본 적용).",
            "편집실 이중 버퍼(A/B 슬롯) 첫 로딩 경쟁 상태를 수정해, 외부망에서도 클립 화면이 뒤바뀌지 않습니다.",
            "편집실 시간 지정 블러 미리보기가 지정된 시간 구간에 맞춰 정확히 표시되고 재생 중에도 실시간으로 갱신됩니다.",
            "영상을 열 때 이미 불러온 썸네일을 즉시 포스터로 표시해 검은 화면 깜빡임을 없애고, 현재 영상이 준비된 뒤 다음 영상 프록시까지 백그라운드로 미리 담아 둡니다.",
            "빠른 편집이나 편집실에서 저장한 영상은 보관함에서 처음 보일 때 은은한 테두리와 '방금 저장됨' 알약 표시로 바로 알아볼 수 있고, 그 영상을 열거나 새로고침·로그아웃하면 표시가 사라집니다.",
        ],
    },
    {
        "version": "1.3.1",
        "date": "2026-12-27",
        "title": "편집실 오디오·미디어 선택 개선 · 얼굴 스캔 복구 · 정보 창 오류 수정",
        "items": [
            "편집실 '오디오 파형' 화면을 더 작고 간결하게 정리하고, '현재 영상 길이에 맞추기'와 적용(✓)·취소(✕) 버튼을 추가했습니다.",
            "편집실 '오디오 추가'에서 유튜브 링크를 바로 붙여넣어 MP3로 받아 배경음악으로 넣을 수 있습니다.",
            "타임라인의 배경음악 클립 양쪽 끝을 끌어 길이를 줄이거나 늘일 수 있습니다.",
            "재생 중 일시정지 버튼이 옆으로 나란한 ‖ 모양으로 바르게 표시됩니다.",
            "'편집실로 보내기'는 기본적으로 새 편집 프로젝트를 만들고, 옆의 ▾ 버튼으로 기존 프로젝트를 골라 보낼 수도 있습니다.",
            "편집실 '미디어 추가'를 누르면 보관함 전체가 '편집실 미디어 선택 모드'로 바뀌어, 검색·날짜·컬렉션을 그대로 쓰며 여러 개를 순서대로 고를 수 있습니다.",
            "썸네일을 실수로 빈 곳에 끌어다 놓아도 새 사진으로 업로드되지 않습니다.",
            "얼굴 스캔이 실제로 얼굴을 찾도록 인식 기능을 구현하고, 선택 AI 구성요소 설치 도구(tools/install_ai.py)를 추가했습니다. 구성요소가 없으면 화면에 안내 문구를 보여 줍니다.",
            "사진·영상 정보 창을 열 때 발생하던 오류를 고쳤습니다.",
        ],
    },
    {
        "version": "1.3.0",
        "date": "2026-12-27",
        "title": "즉각 반응 UX(Finder식 업로드·컬렉션) · CPU 비례 워커 확장 · macOS/iOS 글래스 UI 컴포넌트",
        "items": [
            "즐겨찾기·삭제·컬렉션 추가/제거/생성/삭제를 전체 그리드 재렌더링 없이 제자리(in-place)에서 즉시 반영하고, 서버 오류 시 깔끔하게 되돌립니다.",
            "파일 업로드 시 로컬 미리보기 카드를 그리드 맨 앞에 즉시 띄우고, 업로드가 끝나는 순간 추가 목록 조회 없이 바로 실제 카드로 교체합니다. 동시 업로드를 6개 병렬 큐로 처리합니다.",
            "다운로드가 끝나면 캐시에 막히지 않고 보관함·컬렉션 그리드와 사이드바 개수가 즉시 갱신되며, 활성 작업이 없을 때는 백그라운드 폴링을 완전히 멈춰 자원을 쓰지 않습니다.",
            "컬렉션 탭 전환과 컬렉션 선택 창이 메모리 캐시에서 바로 열리고(0ms), QuickLook 사진 보기에서 좌/우(←/→) 탐색과 인접 ±1·±2 항목 미리 불러오기를 지원합니다.",
            "서버 CPU 코어 수에 맞춰 수집·프록시·편집·다운로드·사진편집·프레임/오디오 추출 워커 동시성을 자동 확장합니다(Linux·macOS·Windows 공통, 환경변수로 조정 가능).",
            "공유 macOS/iOS 글래스 UI 컴포넌트 시스템(kp-components.css)을 도입해 Video Studio 내부 팝업·전환 메뉴·모달, QuickLook 편집 팝업, 앱 전체 버튼·세그먼트·슬라이더·모달을 정제했습니다.",
        ],
    },
    {
        "version": "1.2.2",
        "date": "2026-12-27",
        "title": "사진 FullQuickEdit(가우시안 블러·iOS 기울기·원근) · 스마트 붙여넣기 · 그리드 개선",
        "items": [
            "사진 편집에 가우시안 블러 도구를 추가했습니다. 브러시 크기에 맞는 원형 커서, 브러시/사각형 모드 전환·크기·강도 슬라이더 팝업(바깥 클릭으로 닫힘), 드래그·크기 조절 가능한 사각형 블러 영역을 지원하며 저장 시 실제 가우시안 블러가 적용됩니다.",
            "사진 편집에 iOS 사진 스타일 기울기·원근 보정(수평 회전 -45°~+45°, 좌우/상하 원근 -30~+30)을 추가했습니다. 조정 중 3×3 격자와 자동 맞춤 프레임이 표시되어 저장 후 검은 모서리가 남지 않습니다.",
            "보관함이나 컬렉션에서 업로드(파일 선택·드래그·붙여넣기)가 끝나면 스크롤이나 열린 창을 유지한 채 썸네일 그리드만 부분 새로고침합니다.",
            "다중 선택 하단 플로팅 바를 더 또렷하고 여유 있게 키우고, 사이드바와 같은 스타일의 아이콘을 각 버튼에 추가했습니다.",
            "카드를 누른 뒤 Shift + 클릭으로 보관함과 컬렉션에서 연속 범위를 한 번에 다중 선택할 수 있습니다.",
            "썸네일 그리드 가로 확대/축소 열 수를 최소 3열에서 최대 10열로 깔끔하게 제한하고 사용자별로 저장합니다.",
            "스마트 붙여넣기(Ctrl/Cmd+V)를 추가했습니다. 입력창 밖에서 이미지를 붙여넣으면 바로 업로드되고, 유튜브 등 지원 영상 링크를 붙여넣으면 다운로드 대기열에 바로 추가됩니다.",
        ],
    },
    {
        "version": "1.2.1.3",
        "date": "2026-12-27",
        "title": "편집실 텍스트 오버레이 · 전환 버튼 · 레이어 선택 · 프로젝트 삭제 수정",
        "items": [
            "편집실 'T 텍스트'로 추가한 글자가 오버레이 레이어에 바로 보이고, 미리보기에서 드래그해 옮길 수 있습니다. 예전 자막 텍스트도 옮길 수 있는 오버레이로 바뀝니다.",
            "텍스트·이미지 오버레이를 끌면 가운데·3분할·안전 여백 선에 자석처럼 붙고 안내선이 보입니다. Alt를 누르면 자유롭게 움직입니다.",
            "타임라인 오버레이 블록을 옮기거나 길이를 조절하면 각 영상 클립의 시작·끝과 플레이헤드에 맞춰 붙습니다.",
            "클립 사이 전환 버튼을 가운데에 더 큰 원으로 키워 누르기 쉽게 했습니다.",
            "타임라인 순서를 영상 클립, 오디오, 오버레이 순으로 정리했습니다.",
            "영상·오디오·텍스트·이미지 등 어느 레이어의 항목이든 눌러 선택하고, 편집하거나 삭제(Delete 키 포함)할 수 있습니다.",
            "마지막 편집 프로젝트를 삭제하면 다시 나타나던 문제를 고쳤습니다. 열린 프로젝트에서도 삭제할 수 있습니다.",
            "캡처한 프레임을 업로드한 사진과 똑같이 다룹니다. v1.2.1.2 이전에 캡처한 프레임도 열면 보관함 사진으로 연결되어 편집·태그·컬렉션·삭제·다운로드를 그대로 쓸 수 있습니다.",
        ],
    },
    {
        "version": "1.2.1.2",
        "date": "2026-12-26",
        "title": "캡처 프레임 보관함 저장 · 사이드바 정리 · 비슷한 비디오 개선",
        "items": [
            "영상에서 캡처한 프레임을 보관함에 실제 사진으로 저장합니다. 보관함·사진 필터·QuickView·편집·다운로드·컬렉션·편집실 이미지 오버레이에서 바로 쓸 수 있습니다.",
            "컬렉션의 '추출한 프레임'에서 프레임을 눌러도 사진 보기가 열리지 않던 문제를 고쳤습니다.",
            "사이드바의 별도 컬렉션 목록을 없애 작업 표시줄 공간을 넓혔습니다. 컬렉션은 '컬렉션' 탭에서 엽니다.",
            "접힌 사이드바 하단의 설정·테마·로그아웃 아이콘을 같은 중심선에 맞췄습니다.",
            "어느 탭에서 '비슷한 비디오'를 눌러도 보관함의 유사 영상 결과로 바로 이동합니다.",
            "비슷한 비디오가 최근 800개만 보던 제한을 없애고, 썸네일 시각 특징과 채널·태그·제목을 중심으로 실제 비슷한 영상을 먼저 보여 줍니다.",
        ],
    },
    {
        "version": "1.2.1.1",
        "date": "2026-12-26",
        "title": "QuickView 기본 화면을 순수 영상 플레이어로 정리",
        "items": [
            "영상을 클릭해 여는 QuickView 하단 바에서 미니 플레이어 전용 '미니 편집'·'유사 영상' 버튼이 보이던 문제를 고쳤습니다.",
            "편집 도구는 오른쪽 위 연필(편집) 버튼을 눌렀을 때만 열리고, 편집을 닫으면 다시 영상 컨트롤만 보입니다.",
            "QuickView 하단 재생 바를 위쪽 바와 같은 좌우 20px 여백까지 넓혀 타임라인이 QuickView 너비만큼 길게 표시됩니다.",
        ],
    },
    {
        "version": "1.2.1",
        "date": "2026-12-26",
        "title": "편집실 프로젝트 목록 · 오버레이 레이어 · FullQuickEdit · 필터/속도 대폭 개선",
        "items": [
            "보관함 탭 즉시 전환(캐시 즉시 렌더 + 점진적 카드 로드) 및 SQLite 연결/인덱스 최적화",
            "편집실 전용 프로젝트 목록 화면·저장 후 자동 이동·실시간 진행률 표시 및 저장 버그 수정",
            "편집실 오버레이 트랙(자유 이동·크기 조절 텍스트 & 이미지 오버레이) 및 FullQuickEdit 변형(회전·반전·크롭) 통합",
            "영상·사진 추가 모달, 전환 효과 팝오버, 보관함 다중선택 편집실 보내기, 편집실 내 파일 바로 업로드 구현",
            "QuickView 전체화면/미니플레이어 FullQuickEdit 안정화, 보관함 필터(#해시태그·다중 토큰·종류/태그 조합) 및 사이드바/대비 개선",
            "P0 안정화: shutil 누락 수정, 전체 사용자 통합 RAM 예산, RAM 우선 내보내기 임시폴더, 키프레임 컷 검증, 출력 해상도(원본/720p/1080p/4K), 원본 변경 캐시 무효화",
        ],
    },
    {
        "version": "1.2.0",
        "date": "2026-12-26",
        "title": "전체화면 편집 수정 · 중간 구간 잘라내기 · 편집실 타임라인 정리",
        "highlights": [
            "전체화면에서 영상·사진 편집 버튼을 눌렀을 때 화면이 안 뜨던 문제 수정 (전체화면을 부드럽게 빠져나와 편집 화면을 바로 표시)",
            "편집실 중간 잘라내기 기능 추가: 영상의 앞·뒤는 남기고 중간의 불필요한 구간만 여러 곳 잘라내어 자연스럽게 이어 붙이기 + 미리보기 자동 건너뛰기",
            "편집실 타임라인 정리: 한 줄 가로 트랙으로 깔끔하게 정돈하고, 클립 사이 전환 버튼은 작고 절제된 모양으로 다듬어 적용된 전환만 한눈에 표시",
            "유튜브 한글 제목 다운로드 수정: 100% 완료 후 한글 제목 영상이 저장되지 않던 문제 해결 (한글 제목 보존 및 정상 등록)",
            "상단 오른쪽에 떠 있던 파란 숫자 알림 배지 제거",
        ],
    },
    {
        "version": "1.1.0.1",
        "date": "2026-12-26",
        "title": "유튜브 다운로드 오류(error code 2) 수정",
        "highlights": [
            "yt-dlp가 지원하지 않는 --proto 플래그 때문에 모든 다운로드가 즉시 실패하던 문제 수정",
            "http/https 전용 프로토콜 제한은 yt-dlp 실행 보호 스크립트에서 계속 적용 (file·ftp 등 차단, 내부망 주소 차단 유지)",
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-12-26",
        "title": "편집실(2트랙 타임라인 · 유튜브 파형 구간 자르기 · 한 줄 자막 · 자동 낮춤)",
        "highlights": [
            "지연 로딩 편집실 탭: 보관함 첫 화면 로딩 시 편집실 스크립트 0건 요청, 편집실 버튼 호버/포커스 프리워밍",
            "보관함 단일·다중 선택으로 편집실에 바로 추가 (영상·사진은 영상 트랙, 오디오는 배경음악 트랙 자동 분류)",
            "시안 A 2트랙 타임라인: 드래그·버튼 순서 변경, 구간 자르기, 배속(0.5x~2x), 클립 사이 전환 효과(바로 전환·부드럽게 이어짐·서서히 페이드)",
            "시안 C 유튜브·보관함 미니 파형 자르기(wavesurfer.js): 유튜브 링크에서 바로 보관함 저장 후 파형으로 원하는 구간만 배경음악 트랙에 삽입",
            "실사용 핵심 5종: 중간 나누기·되돌리기(Ctrl+Z), 사진 슬라이드쇼(기본 3초·부드러운 줌), 한글 깨짐 없는 한 줄 자막(Pillow 오버레이), 오디오 페이드·배경음악 자동 낮춤, 사용자별 자동 임시 저장 및 흐린 배경 채우기",
            "v1.0.1 보안 점검 정보 항목 4건(I1~I4) 보완 완료",
        ],
    },
    {
        "version": "1.0.1",
        "date": "2026-12-26",
        "title": "외부 망 썸네일 고속화 · 구간 오디오 추출 · 편집 에셋 지연 로딩",
        "highlights": [
            "외부 망 썸네일 고속화: 첫 화면 우선 로딩 + 화면 밖 지연 로딩(lazy), ?v= 영구 캐시 복구, 소유자 검증 메모리 LRU 캐시 및 경량 WebP 자동 전송",
            "구간 오디오 추출(MP3 192k / M4A AAC): 영상 전체 또는 자르기 구간의 오디오를 보관함에 저장(썸네일 커버 자동 승계)하거나 바로 다운로드",
            "Low Floor / High Ceiling 편집 UI: 영상 미니 플레이어에는 자주 쓰는 자르기·크롭·회전만 유지하고 오디오 추출은 영상 전체 보기(Full View)에 배치, 오디오 항목은 편집 화면에서 바로 구간 추출",
            "미디어 타입별 편집 에셋 지연 로딩 + 편집 버튼 호버/포커스 프리워밍으로 첫 화면 로딩과 감상 시 편집 스크립트 0건 로드",
        ],
    },
    {
        "version": "1.0.0.1",
        "date": "2026-12-26",
        "title": "전용 yt-dlp 가상환경 인식 오류 수정",
        "highlights": [
            "전용 yt-dlp 가상환경 심볼릭 링크 인식 오류 수정 — 관리자 화면에서 최신 버전 확인 및 자동 업데이트 정상 동작",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-12-26",
        "title": "KeepPlay v1.0.0 정식 출시",
        "highlights": [
            "KeepPlay 리브랜딩 및 모듈러 모놀리스 아키텍처 완성",
            "내장 yt-dlp 듀얼 다운로더: 빠른 팝오버(4종) + 하이실링 다운로드 탭(9단계 화질, 채널·재생목록 자동 감지, 멀티 URL 일괄 붙여넣기, 암호화 cookies.txt, 안전한 추가 플래그, 스마트 YouTube 속도 조절 및 429 자동 백오프)",
            "대용량 기록에도 쾌적한 서버 페이지네이션(페이지당 10/25/50/100개) 및 목록/썸네일 보기 전환",
            "왼쪽 사이드바 작업 표시줄의 단일 다운로드 항목 + 클릭 시 오른쪽 상세 팝오버",
            "통합 QuickView 실시간 MP3 이퀄라이저 및 사이드바 최소화 연속 오디오 플레이어",
            "멀티유저 지정 저장 용량 한도(GB) 및 관리자 동시성 실시간 튜닝 API",
            "OS 공용 암호화 키(표준 0600 키 파일 & 비밀번호 잠금 master.key.enc) 및 잠금 해제 화면",
            "움직이는 썸네일 기반 비동기 의미 검색(ml-svc) 통합(미연결 시 즉시 제목 검색 폴백)",
            "Windows·macOS·Linux 공용 255자 안전 이름 규칙 적용",
        ],
    },
    {
        "version": "0.2.6",
        "date": "2026-12-26",
        "title": "폴더/컬렉션 업로드 · 즉각 줌 · 랜덤 쇼츠 바",
        "highlights": [
            "사이드바 컬렉션 드래그앤드롭 폴더 업로드 및 인라인 이름 변경",
            "Shift + 마우스 휠 즉각 갤러리 줌",
            "같은 비율·비슷한 길이 영상 랜덤 쇼츠 릴 바",
            "컬렉션 동시 생성 직렬화 및 휴지통 중복 연결 차단(v0.2.6.1)",
        ],
    },
    {
        "version": "0.2.5",
        "date": "2026-12-25",
        "title": "자동 HTTPS 세션 쿠키 & LAN/터널 공용 로그인",
        "highlights": [
            "cookie_secure=auto 모드로 HTTPS(__Host-)와 로컬 LAN 로그인 동시 지원",
            "프록시 헤더 위조 차단(proxy_headers=False) 및 양쪽 쿠키 안전 폐기",
        ],
    },
]


class UnlockRequest(BaseModel):
    passphrase: str = Field(min_length=1, max_length=256)


def _check_unlock_rate_limit(ip: str) -> None:
    now = time.monotonic()
    with _UNLOCK_LOCK:
        if len(_UNLOCK_ATTEMPTS) > _UNLOCK_MAX_TRACKED_IPS:
            stale_ips = [
                k for k, ts in _UNLOCK_ATTEMPTS.items()
                if not ts or (now - ts[-1]) >= _UNLOCK_WINDOW_SEC
            ]
            for k in stale_ips:
                _UNLOCK_ATTEMPTS.pop(k, None)
        bucket = [t for t in _UNLOCK_ATTEMPTS.get(ip, []) if (now - t) < _UNLOCK_WINDOW_SEC]
        if len(bucket) >= _UNLOCK_MAX_ATTEMPTS:
            _UNLOCK_ATTEMPTS[ip] = bucket
            raise HTTPException(
                status_code=429,
                detail="잠금 해제 시도가 너무 많습니다. 1분 후 다시 시도해 주세요.",
            )
        bucket.append(now)
        _UNLOCK_ATTEMPTS[ip] = bucket


def reset_unlock_rate_limit() -> None:
    """Clear in-memory unlock attempts (used by tests)."""
    with _UNLOCK_LOCK:
        _UNLOCK_ATTEMPTS.clear()


@router.get("/unlock-status")
def get_unlock_status(request: Request, response: Response) -> dict[str, Any]:
    """Minimal public status so the UI knows whether to show the Vault Unlock screen."""
    response.headers.update(NO_STORE_HEADERS)
    return {
        "locked": bool(getattr(request.app.state, "vault_locked", False)),
        "key_mode": str(getattr(request.app.state, "key_mode", "file")),
    }


@router.post("/unlock")
def unlock_vault(
    payload: UnlockRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Unlock a passphrase-wrapped master.key.enc into RAM (rate-limited)."""
    ip = _client_ip(request)
    _check_unlock_rate_limit(ip)

    if not getattr(request.app.state, "vault_locked", False):
        response.headers.update(NO_STORE_HEADERS)
        return {"ok": True, "locked": False}

    key_path = getattr(request.app.state, "key_path", None)
    if key_path is None or not key_path.exists():
        raise HTTPException(status_code=500, detail="암호화된 마스터 키 파일을 찾을 수 없습니다.")

    try:
        master_key = unwrap_master_key(key_path.read_bytes(), payload.passphrase)
    except VaultCryptoError as exc:
        raise HTTPException(status_code=403, detail="볼트 비밀번호가 올바르지 않습니다.") from exc

    # Activate master key in RAM and propagate to all workers.
    request.app.state.master_key = master_key
    request.app.state.vault_locked = False
    for attr in ("ingest_worker", "edit_worker", "studio_warmup", "studio_worker", "proxy_worker", "download_worker", "semantic_service", "ai_engine"):
        w = getattr(request.app.state, attr, None)
        if w is not None:
            if hasattr(w, "set_master_key"):
                w.set_master_key(master_key)
            elif hasattr(w, "master_key"):
                w.master_key = master_key

    # Start background workers if enabled and not yet running.
    cfg = request.app.state.settings
    if cfg.enable_worker:
        for attr in ("ingest_worker", "proxy_worker", "semantic_service", "ai_engine"):
            w = getattr(request.app.state, attr, None)
            if w is not None and hasattr(w, "start"):
                w.start()

    # Unlock event: backfill existing unscanned AI/face items for every account.
    ai_engine = getattr(request.app.state, "ai_engine", None)
    if ai_engine is not None and hasattr(ai_engine, "notify_all_owners"):
        ai_engine.notify_all_owners()

    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "locked": False}


@router.get("/info")
def get_system_info(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    started_at = float(getattr(request.app.state, "started_at", time.monotonic()))
    uptime_sec = max(0, int(time.monotonic() - started_at))
    app_key = id(request.app)
    now_m = time.monotonic()
    cached_probes: dict[str, Any] | None = None
    with _SYSINFO_CACHE_LOCK:
        entry = _SYSINFO_CACHE.get(app_key)
        if entry is not None and (now_m - entry[0]) < _SYSINFO_CACHE_TTL_SEC:
            cached_probes = entry[1]
    if cached_probes is None:
        dl_worker = request.app.state.download_worker
        ytdlp_status = dl_worker.engine.get_status()
        cached_probes = {
            "ytdlp_version": ytdlp_status.get("version"),
            "nvenc_available": bool(detect_nvenc_available()),
        }
        with _SYSINFO_CACHE_LOCK:
            _SYSINFO_CACHE[app_key] = (now_m, cached_probes)

    semantic = getattr(request.app.state, "semantic_service", None)
    sem_status = (
        semantic.get_status(owner_id=None if user.is_admin else user.id)
        if semantic is not None
        else {"enabled": False, "healthy": False, "indexed_count": 0, "total_count": 0}
    )
    response.headers.update(NO_STORE_HEADERS)
    return {
        "app_name": APP_NAME,
        "version": __version__,
        "key_mode": str(getattr(request.app.state, "key_mode", "file")),
        "locked": bool(getattr(request.app.state, "vault_locked", False)),
        "uptime_sec": uptime_sec,
        "ytdlp_version": cached_probes["ytdlp_version"],
        "nvenc_available": cached_probes["nvenc_available"],
        "semantic_search": sem_status,
    }


@router.get("/patch-notes")
def get_patch_notes(
    response: Response,
    _user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    response.headers.update(NO_STORE_HEADERS)
    return {
        "current_version": __version__,
        "notes": PATCH_NOTES,
    }
