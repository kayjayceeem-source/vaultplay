/* KeepPlay v1.0.0 Admin Panel: Multi-User Management, Designated Storage Quotas & yt-dlp Engine. */
(function () {
  "use strict";

  var AVATAR_COLORS = ["#2563eb", "#d97706", "#16a34a", "#7c3aed", "#db2777", "#0891b2"];

  function createAdminPanel(opts) {
    opts = opts || {};
    var totalUsedEl = document.getElementById("adminTotalUsed");
    var totalCapEl = document.getElementById("adminTotalCap");
    var totalBarEl = document.getElementById("adminTotalBar");
    var totalLegendEl = document.getElementById("adminTotalLegend");
    var diskFreeEl = document.getElementById("adminDiskFree");
    var diskBarEl = document.getElementById("adminDiskBar");
    var userCountEl = document.getElementById("adminUserCount");
    var defaultQuotaInput = document.getElementById("adminDefaultQuotaGb");
    var defaultQuotaSaveBtn = document.getElementById("adminDefaultQuotaSaveBtn");
    var addUserBtn = document.getElementById("adminAddUserBtn");
    var userListEl = document.getElementById("adminUserList");

    var ytdlpBadge = document.getElementById("adminYtdlpBadge");
    var ytdlpVersionEl = document.getElementById("adminYtdlpVersion");
    var ytdlpMetaEl = document.getElementById("adminYtdlpMeta");
    var ytdlpAutoBtn = document.getElementById("adminYtdlpAutoBtn");
    var ytdlpUpdateBtn = document.getElementById("adminYtdlpUpdateBtn");

    var overview = null;
    var ytdlpStatus = null;

    function fmtBytes(n) {
      return window.VP_UI.formatBytes(n);
    }

    function openAddUserModal() {
      if (!opts.openModal) return;
      var card = document.createElement("div");
      card.className = "admin-modal-body";

      var h = document.createElement("h3");
      h.className = "modal-title";
      h.textContent = "새 계정 추가";
      card.appendChild(h);

      var form = document.createElement("form");
      form.className = "admin-modal-form";

      function makeField(labelText, inputEl) {
        var lbl = document.createElement("label");
        lbl.className = "field";
        var sp = document.createElement("span");
        sp.textContent = labelText;
        lbl.appendChild(sp);
        lbl.appendChild(inputEl);
        return lbl;
      }

      var uIn = document.createElement("input");
      uIn.type = "text";
      uIn.required = true;
      uIn.placeholder = "예: dad";
      uIn.autocomplete = "off";

      var pIn = document.createElement("input");
      pIn.type = "password";
      pIn.required = true;
      pIn.minLength = 8;
      pIn.placeholder = "8자 이상";
      pIn.autocomplete = "new-password";

      var qIn = document.createElement("input");
      qIn.type = "number";
      qIn.min = "0";
      qIn.step = "1";
      qIn.placeholder = "비우면 기본 한도 · 0이면 무제한 (GB)";

      var admRow = document.createElement("label");
      admRow.className = "admin-check-row";
      var admChk = document.createElement("input");
      admChk.type = "checkbox";
      var admLbl = document.createElement("span");
      admLbl.textContent = "관리자 권한 부여";
      admRow.appendChild(admChk);
      admRow.appendChild(admLbl);

      form.appendChild(makeField("사용자 이름", uIn));
      form.appendChild(makeField("비밀번호", pIn));
      form.appendChild(makeField("지정 용량 (GB, 선택)", qIn));
      form.appendChild(admRow);

      var errEl = document.createElement("p");
      errEl.className = "form-error";
      errEl.hidden = true;
      form.appendChild(errEl);

      var foot = document.createElement("div");
      foot.className = "modal-foot";
      var cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "uk-btn uk-btn-ghost";
      cancelBtn.textContent = "취소";
      cancelBtn.addEventListener("click", function () { if (opts.closeModal) opts.closeModal(); });
      var saveBtn = document.createElement("button");
      saveBtn.type = "submit";
      saveBtn.className = "uk-btn uk-btn-primary";
      saveBtn.textContent = "계정 생성";
      foot.appendChild(cancelBtn);
      foot.appendChild(saveBtn);
      form.appendChild(foot);

      form.addEventListener("submit", function (ev) {
        ev.preventDefault();
        errEl.hidden = true;
        var payload = {
          username: uIn.value.trim(),
          password: pIn.value,
          is_admin: admChk.checked,
        };
        var qRaw = qIn.value.trim();
        if (qRaw !== "") {
          var qGb = Number(qRaw);
          payload.quota_mb = qGb <= 0 ? "unlimited" : Math.round(qGb * 1024);
        }
        window.VP_API.createAdminUser(payload).then(function () {
          if (opts.closeModal) opts.closeModal();
          if (opts.onToast) opts.onToast("계정을 생성했습니다.");
          refresh();
        }).catch(function (err) {
          errEl.textContent = err.message || "계정 생성에 실패했습니다.";
          errEl.hidden = false;
        });
      });

      card.appendChild(form);
      opts.openModal(card);
      uIn.focus();
    }

    function openQuotaModal(u) {
      if (!opts.openModal) return;
      var card = document.createElement("div");
      card.className = "admin-modal-body";
      var h = document.createElement("h3");
      h.className = "modal-title";
      h.textContent = u.username + " 용량 변경";
      card.appendChild(h);

      var form = document.createElement("form");
      form.className = "admin-modal-form";

      var modeSel = document.createElement("select");
      modeSel.className = "minimal-select full";
      [
        { v: "default", t: "기본 한도 따르기" },
        { v: "unlimited", t: "무제한" },
        { v: "limit", t: "직접 용량 지정 (GB)" },
      ].forEach(function (o) {
        var op = document.createElement("option");
        op.value = o.v;
        op.textContent = o.t;
        modeSel.appendChild(op);
      });
      if (u.quota_bytes === 0) modeSel.value = "unlimited";
      else if (u.quota_bytes && u.quota_bytes > 0) modeSel.value = "limit";
      else modeSel.value = "default";

      var gbIn = document.createElement("input");
      gbIn.type = "number";
      gbIn.min = "1";
      gbIn.step = "1";
      gbIn.value = (u.quota_bytes && u.quota_bytes > 0) ? String(Math.max(1, Math.round(u.quota_bytes / (1024 * 1024 * 1024)))) : "100";

      var gbWrap = document.createElement("label");
      gbWrap.className = "field";
      var gbSp = document.createElement("span");
      gbSp.textContent = "지정 용량 (GB)";
      gbWrap.appendChild(gbSp);
      gbWrap.appendChild(gbIn);
      gbWrap.hidden = modeSel.value !== "limit";

      modeSel.addEventListener("change", function () {
        gbWrap.hidden = modeSel.value !== "limit";
      });

      var modeWrap = document.createElement("label");
      modeWrap.className = "field";
      var modeSp = document.createElement("span");
      modeSp.textContent = "한도 방식";
      modeWrap.appendChild(modeSp);
      modeWrap.appendChild(modeSel);

      form.appendChild(modeWrap);
      form.appendChild(gbWrap);

      var foot = document.createElement("div");
      foot.className = "modal-foot";
      var cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "uk-btn uk-btn-ghost";
      cancelBtn.textContent = "취소";
      cancelBtn.addEventListener("click", function () { if (opts.closeModal) opts.closeModal(); });
      var saveBtn = document.createElement("button");
      saveBtn.type = "submit";
      saveBtn.className = "uk-btn uk-btn-primary";
      saveBtn.textContent = "저장";
      foot.appendChild(cancelBtn);
      foot.appendChild(saveBtn);
      form.appendChild(foot);

      form.addEventListener("submit", function (ev) {
        ev.preventDefault();
        var payload = { quota_mode: modeSel.value };
        if (modeSel.value === "limit") {
          payload.quota_mb = Math.max(1, Math.round(Number(gbIn.value || 1) * 1024));
        }
        window.VP_API.patchAdminUser(u.id, payload).then(function () {
          if (opts.closeModal) opts.closeModal();
          if (opts.onToast) opts.onToast(u.username + " 용량 한도를 업데이트했습니다.");
          refresh();
          if (opts.onQuotaChanged) opts.onQuotaChanged();
        }).catch(function (err) {
          if (opts.onToast) opts.onToast(err.message || "용량 변경 실패", true);
        });
      });

      card.appendChild(form);
      opts.openModal(card);
    }

    function openPasswordModal(u) {
      if (!opts.openModal) return;
      var card = document.createElement("div");
      card.className = "admin-modal-body";
      var h = document.createElement("h3");
      h.className = "modal-title";
      h.textContent = u.username + " 비밀번호 재설정";
      card.appendChild(h);

      var form = document.createElement("form");
      form.className = "admin-modal-form";

      var pIn = document.createElement("input");
      pIn.type = "password";
      pIn.required = true;
      pIn.minLength = 8;
      pIn.placeholder = "새 비밀번호 (8자 이상)";
      pIn.autocomplete = "new-password";

      var lbl = document.createElement("label");
      lbl.className = "field";
      var sp = document.createElement("span");
      sp.textContent = "새 비밀번호 (저장 시 기존 세션 즉시 해제)";
      lbl.appendChild(sp);
      lbl.appendChild(pIn);
      form.appendChild(lbl);

      var foot = document.createElement("div");
      foot.className = "modal-foot";
      var cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "uk-btn uk-btn-ghost";
      cancelBtn.textContent = "취소";
      cancelBtn.addEventListener("click", function () { if (opts.closeModal) opts.closeModal(); });
      var saveBtn = document.createElement("button");
      saveBtn.type = "submit";
      saveBtn.className = "uk-btn uk-btn-primary";
      saveBtn.textContent = "재설정";
      foot.appendChild(cancelBtn);
      foot.appendChild(saveBtn);
      form.appendChild(foot);

      form.addEventListener("submit", function (ev) {
        ev.preventDefault();
        window.VP_API.patchAdminUser(u.id, { password: pIn.value }).then(function () {
          if (opts.closeModal) opts.closeModal();
          if (opts.onToast) opts.onToast(u.username + " 비밀번호를 재설정했습니다.");
        }).catch(function (err) {
          if (opts.onToast) opts.onToast(err.message || "재설정 실패", true);
        });
      });

      card.appendChild(form);
      opts.openModal(card);
      pIn.focus();
    }

    function renderOverview() {
      if (!overview) return;
      if (totalUsedEl) totalUsedEl.textContent = fmtBytes(overview.total_used_bytes);
      if (totalCapEl) totalCapEl.textContent = "/ " + fmtBytes(overview.disk_total_bytes);
      if (diskFreeEl) diskFreeEl.textContent = fmtBytes(overview.disk_free_bytes);

      var diskTotal = Math.max(1, overview.disk_total_bytes || 1);
      if (diskBarEl) {
        var freePct = Math.max(3, Math.min(100, Math.round((overview.disk_free_bytes / diskTotal) * 100)));
        diskBarEl.style.width = freePct + "%";
      }

      if (totalBarEl) {
        totalBarEl.textContent = "";
        (overview.users || []).forEach(function (u, idx) {
          if (!u.used_bytes) return;
          var seg = document.createElement("span");
          seg.className = "admin-bar-seg";
          seg.style.width = Math.max(1, (u.used_bytes / diskTotal) * 100) + "%";
          seg.style.background = AVATAR_COLORS[idx % AVATAR_COLORS.length];
          totalBarEl.appendChild(seg);
        });
      }

      if (totalLegendEl) {
        totalLegendEl.textContent = "";
        (overview.users || []).slice(0, 5).forEach(function (u, idx) {
          var item = document.createElement("span");
          item.className = "admin-legend-item";
          var dot = document.createElement("span");
          dot.className = "admin-legend-dot";
          dot.style.background = AVATAR_COLORS[idx % AVATAR_COLORS.length];
          item.appendChild(dot);
          var txt = document.createElement("span");
          txt.textContent = u.username + " " + fmtBytes(u.used_bytes);
          item.appendChild(txt);
          totalLegendEl.appendChild(item);
        });
      }

      if (userCountEl) userCountEl.textContent = (overview.users || []).length + "명";
      if (defaultQuotaInput) {
        defaultQuotaInput.value = overview.storage_quota_default_mb
          ? String(Math.round(overview.storage_quota_default_mb / 1024))
          : "";
      }

      if (userListEl) {
        userListEl.textContent = "";
        var curUser = opts.getUser ? opts.getUser() : null;
        (overview.users || []).forEach(function (u, idx) {
          var row = document.createElement("div");
          row.className = "admin-user-row" + (u.is_active ? "" : " is-disabled");

          var left = document.createElement("div");
          left.className = "admin-user-ident";
          var av = document.createElement("div");
          av.className = "admin-avatar";
          av.style.background = AVATAR_COLORS[idx % AVATAR_COLORS.length];
          av.textContent = (u.username || "?").charAt(0).toUpperCase();
          left.appendChild(av);

          var nameBox = document.createElement("div");
          nameBox.className = "admin-user-namebox";
          var nm = document.createElement("div");
          nm.className = "admin-user-name";
          nm.textContent = u.username;
          nameBox.appendChild(nm);

          var role = document.createElement("span");
          role.className = "admin-role-pill" + (u.is_admin ? " is-admin" : "");
          role.textContent = !u.is_active ? "비활성" : (u.is_admin ? "관리자" : "일반");
          nameBox.appendChild(role);
          left.appendChild(nameBox);
          row.appendChild(left);

          var mid = document.createElement("div");
          mid.className = "admin-user-usage";
          var uTop = document.createElement("div");
          uTop.className = "admin-usage-top";
          var uUsed = document.createElement("strong");
          uUsed.textContent = fmtBytes(u.used_bytes) + " 사용";
          var uLim = document.createElement("span");
          uLim.className = "admin-usage-limit";
          if (u.effective_quota_bytes) {
            var pct = Math.min(100, Math.round((u.used_bytes / u.effective_quota_bytes) * 100));
            uLim.textContent = fmtBytes(u.effective_quota_bytes) + " 중 " + pct + "%";
          } else {
            uLim.textContent = "무제한";
          }
          uTop.appendChild(uUsed);
          uTop.appendChild(uLim);
          mid.appendChild(uTop);

          var track = document.createElement("div");
          track.className = "admin-bar-track";
          var fill = document.createElement("div");
          fill.className = "admin-bar-fill";
          if (u.effective_quota_bytes) {
            fill.style.width = Math.max(2, Math.min(100, Math.round((u.used_bytes / u.effective_quota_bytes) * 100))) + "%";
          } else {
            fill.style.width = "100%";
            fill.classList.add("is-unlimited");
          }
          track.appendChild(fill);
          mid.appendChild(track);

          var uSub = document.createElement("div");
          uSub.className = "admin-usage-sub";
          if (u.effective_quota_bytes) {
            var rem = Math.max(0, u.effective_quota_bytes - u.used_bytes);
            uSub.textContent = "남은 용량 " + fmtBytes(rem) + " · 항목 " + u.item_count + "개 (원본·편집본·휴지통 포함)";
          } else {
            uSub.textContent = "한도 없음 · 항목 " + u.item_count + "개";
          }
          mid.appendChild(uSub);
          row.appendChild(mid);

          var acts = document.createElement("div");
          acts.className = "admin-user-actions";

          var qBtn = document.createElement("button");
          qBtn.type = "button";
          qBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          qBtn.textContent = "용량 변경";
          qBtn.addEventListener("click", function () { openQuotaModal(u); });
          acts.appendChild(qBtn);

          var pBtn = document.createElement("button");
          pBtn.type = "button";
          pBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          pBtn.textContent = "비밀번호 재설정";
          pBtn.addEventListener("click", function () { openPasswordModal(u); });
          acts.appendChild(pBtn);

          if (!curUser || curUser.id !== u.id) {
            var tBtn = document.createElement("button");
            tBtn.type = "button";
            tBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
            tBtn.textContent = u.is_active ? "비활성화" : "활성화";
            tBtn.addEventListener("click", function () {
              var doToggle = function () {
                window.VP_API.patchAdminUser(u.id, { is_active: !u.is_active }).then(function () {
                  if (opts.onToast) opts.onToast(u.username + (u.is_active ? " 계정을 비활성화했습니다." : " 계정을 활성화했습니다."));
                  refresh();
                }).catch(function (err) {
                  if (opts.onToast) opts.onToast(err.message || "상태 변경 실패", true);
                });
              };
              if (u.is_active && window.UIKit && window.UIKit.confirmDialog) {
                window.UIKit.confirmDialog({
                  title: "사용자 계정 비활성화",
                  message: "'" + u.username + "' 계정을 비활성화할까요? 비활성화하면 해당 사용자는 로그인할 수 없습니다.",
                  confirmLabel: "비활성화",
                  danger: true,
                  onConfirm: doToggle,
                });
              } else {
                doToggle();
              }
            });
            acts.appendChild(tBtn);
          }

          row.appendChild(acts);
          userListEl.appendChild(row);
        });
      }
    }

    function renderYtdlp() {
      if (!ytdlpStatus) return;
      if (ytdlpBadge) {
        ytdlpBadge.textContent = ytdlpStatus.available ? "정상" : "미설치";
        ytdlpBadge.className = "admin-status-badge " + (ytdlpStatus.available ? "is-ok" : "is-warn");
      }
      if (ytdlpVersionEl) {
        ytdlpVersionEl.textContent = ytdlpStatus.version || "설치 필요";
      }
      if (ytdlpMetaEl) {
        var bits = [];
        bits.push(ytdlpStatus.isolated_venv ? "본체와 분리된 전용 환경" : "기본 Python 환경");
        if (ytdlpStatus.last_checked_at) {
          bits.push("마지막 확인 " + ytdlpStatus.last_checked_at.replace("T", " ").slice(0, 16) + " UTC");
        }
        if (ytdlpStatus.last_update_status) {
          bits.push(ytdlpStatus.last_update_status);
        }
        ytdlpMetaEl.textContent = bits.join(" · ");
      }
      if (ytdlpAutoBtn) {
        ytdlpAutoBtn.textContent = "자동 업데이트: " + (ytdlpStatus.auto_update ? "매일 (유휴 시)" : "꺼짐");
        ytdlpAutoBtn.classList.toggle("active", Boolean(ytdlpStatus.auto_update));
      }
    }

    var concGlobalEl = document.getElementById("adminConcGlobal");
    var concPerUserEl = document.getElementById("adminConcPerUser");
    var concIngestEl = document.getElementById("adminConcIngest");
    var concSaveBtn = document.getElementById("adminConcSaveBtn");
    var sysKeyModeEl = document.getElementById("adminSysKeyMode");
    var sysNvencEl = document.getElementById("adminSysNvenc");
    var sysSemStatusEl = document.getElementById("adminSysSemStatus");
    var sysSemReindexBtn = document.getElementById("adminSysSemReindexBtn");
    var adminVersionBtn = document.getElementById("adminVersionBtn");

    function toast(msg, isErr) {
      if (opts.onToast) opts.onToast(msg, !!isErr);
    }

    if (adminVersionBtn && typeof opts.onOpenPatchNotes === "function") {
      adminVersionBtn.addEventListener("click", function () {
        opts.onOpenPatchNotes();
      });
    }

    if (concSaveBtn) {
      concSaveBtn.addEventListener("click", function () {
        var payload = {
          download_max_concurrent_global: Number(concGlobalEl && concGlobalEl.value) || 2,
          download_max_concurrent_per_user: Number(concPerUserEl && concPerUserEl.value) || 1,
          ingest_max_concurrent: Number(concIngestEl && concIngestEl.value) || 2,
        };
        concSaveBtn.disabled = true;
        window.VP_API.putAdminConcurrency(payload)
          .then(function (res) {
            if (concGlobalEl) concGlobalEl.value = String(res.download_max_concurrent_global);
            if (concPerUserEl) concPerUserEl.value = String(res.download_max_concurrent_per_user);
            if (concIngestEl) concIngestEl.value = String(res.ingest_max_concurrent);
            toast("동시성 설정이 즉시 적용되었습니다.", false);
          })
          .catch(function (err) { toast(err.message || "동시성 설정 저장 실패", true); })
          .finally(function () { concSaveBtn.disabled = false; });
      });
    }

    if (sysSemReindexBtn) {
      sysSemReindexBtn.addEventListener("click", function () {
        sysSemReindexBtn.disabled = true;
        window.VP_API.triggerSemanticReindex()
          .then(function (res) {
            if (res && res.ok) toast("의미 검색 백그라운드 재인덱싱을 시작했습니다.", false);
            else toast((res && res.detail) || "의미 검색 서비스가 비활성 상태입니다.", false);
            refreshSystemInfo();
          })
          .catch(function (err) { toast(err.message || "재인덱싱 실패", true); })
          .finally(function () { sysSemReindexBtn.disabled = false; });
      });
    }

    function renderConcurrency(c) {
      if (!c) return;
      if (concGlobalEl) concGlobalEl.value = String(c.download_max_concurrent_global || 2);
      if (concPerUserEl) concPerUserEl.value = String(c.download_max_concurrent_per_user || 1);
      if (concIngestEl) concIngestEl.value = String(c.ingest_max_concurrent || 2);
    }

    function renderSystemInfo(info) {
      if (!info) return;
      if (adminVersionBtn && info.version) {
        adminVersionBtn.textContent = "v" + info.version + " · 패치노트";
      }
      if (sysKeyModeEl) {
        var km = info.key_mode === "passphrase"
          ? "비밀번호 잠금 (master.key.enc)"
          : (info.key_mode === "file" ? "표준 0600 키 파일" : String(info.key_mode || "file"));
        sysKeyModeEl.textContent = km;
      }
      if (sysNvencEl) {
        sysNvencEl.textContent = info.nvenc_available ? "NVENC 하드웨어 가속 활성" : "CPU 인코더 (libx264)";
      }
      var sem = info.semantic_search || {};
      if (sysSemStatusEl) {
        if (!sem.enabled) {
          sysSemStatusEl.textContent = "미연결 (제목·태그 검색 자동 폴백)";
        } else {
          sysSemStatusEl.textContent = (sem.healthy ? "연결됨" : "대기/폴백 중") +
            " · 인덱싱 " + (sem.indexed_count || 0) + " / " + (sem.total_count || 0);
        }
      }
      if (sysSemReindexBtn) {
        sysSemReindexBtn.disabled = !sem.enabled;
      }
    }

    function refreshSystemInfo() {
      return window.VP_API.getSystemInfo().then(renderSystemInfo).catch(function () {});
    }

    function refresh() {
      return Promise.all([
        window.VP_API.getAdminOverview().then(function (data) {
          overview = data;
          renderOverview();
        }),
        window.VP_API.getAdminYtdlp().then(function (data) {
          ytdlpStatus = data;
          renderYtdlp();
        }).catch(function () {}),
        window.VP_API.getAdminConcurrency().then(renderConcurrency).catch(function () {}),
        refreshSystemInfo(),
      ]).catch(function (err) {
        toast(err.message || "관리자 정보를 불러오지 못했습니다.", true);
      });
    }

    if (defaultQuotaSaveBtn && defaultQuotaInput) {
      defaultQuotaSaveBtn.addEventListener("click", function () {
        var raw = defaultQuotaInput.value.trim();
        var val = raw === "" ? "" : Math.max(0, Math.round(Number(raw) * 1024));
        window.VP_API.patchAdminSettings({ storage_quota_default_mb: val }).then(function () {
          if (opts.onToast) opts.onToast("기본 용량 한도를 저장했습니다.");
          refresh();
          if (opts.onQuotaChanged) opts.onQuotaChanged();
        }).catch(function (err) {
          if (opts.onToast) opts.onToast(err.message || "저장 실패", true);
        });
      });
    }

    if (addUserBtn) addUserBtn.addEventListener("click", openAddUserModal);

    if (ytdlpAutoBtn) {
      ytdlpAutoBtn.addEventListener("click", function () {
        var next = !(ytdlpStatus && ytdlpStatus.auto_update);
        window.VP_API.patchAdminSettings({ ytdlp_auto_update: next }).then(function (res) {
          if (ytdlpStatus) ytdlpStatus.auto_update = Boolean(res.ytdlp_auto_update);
          renderYtdlp();
          if (opts.onToast) opts.onToast(next ? "다운로드 엔진 유휴 자동 업데이트를 켰습니다." : "다운로드 엔진 자동 업데이트를 껐습니다.");
        }).catch(function (err) {
          if (opts.onToast) opts.onToast(err.message || "설정 변경 실패", true);
        });
      });
    }

    if (ytdlpUpdateBtn) {
      ytdlpUpdateBtn.addEventListener("click", function () {
        ytdlpUpdateBtn.disabled = true;
        ytdlpUpdateBtn.textContent = "업데이트 확인 중...";
        window.VP_API.updateAdminYtdlp().then(function (res) {
          if (res && res.ok) {
            var msg = res.updated
              ? ("다운로드 엔진을 " + res.current_version + " 버전으로 업데이트했습니다.")
              : ("이미 최신 버전(" + (res.current_version || "") + ")입니다.");
            if (opts.onToast) opts.onToast(msg);
          } else {
            var errMsg = (res && res.error) || "업데이트 실패";
            if (res && res.rolled_back) errMsg += " (이전 버전으로 자동 복구됨)";
            if (opts.onToast) opts.onToast(errMsg, true);
          }
          return window.VP_API.getAdminYtdlp().then(function (st) {
            ytdlpStatus = st;
            renderYtdlp();
          });
        }).catch(function (err) {
          if (opts.onToast) opts.onToast(err.message || "업데이트 요청 실패", true);
        }).finally(function () {
          ytdlpUpdateBtn.disabled = false;
          ytdlpUpdateBtn.textContent = "최신 버전 확인 및 업데이트";
        });
      });
    }

    function clearSession() {
      overview = null;
      ytdlpStatus = null;
      if (userListEl) userListEl.textContent = "";
    }

    return {
      refresh: refresh,
      clearSession: clearSession,
    };
  }

  window.VP_ADMIN = {
    createAdminPanel: createAdminPanel,
  };
})();
