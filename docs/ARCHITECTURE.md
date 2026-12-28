# 系統架構

適用：主線 `master`（功能基準 `9b73ae7`）。命名空間為 `eime`，系統元件為 `eime_tip.dll`。使用行為見 [操作指南](USAGE.md)，合併前差異見 [歷史分支對照](README.md)。

## 模組與資料流

```mermaid
flowchart TD
    Host[宿主文字輸入框] <--> TSF[EimeTextService / TSF COM]
    TSF --> Keys[按鍵與修飾鍵快照]
    Keys --> State[InputStateMachine]
    State --> Parser[ZhuyinParser]
    State <--> Decoder[ViterbiDecoder]
    Decoder --> Trie[ZhuyinTrie]
    Core[core_dict.txt] --> Loader[DictLoader]
    Custom[custom_words.txt] --> Loader
    Loader --> Trie
    State --> Journal[SyncJournal]
    Journal --> Trie
    State --> Snapshot[EditSnapshot / FIFO 佇列]
    Snapshot --> Session[ITfEditSession]
    Session --> Host
    Session --> Window[CandidateWindow / GDI]
```

| 模組 | 實作位置 | 職責 |
| --- | --- | --- |
| 注音解析 | [zhuyin.h](../engine/include/zhuyin.h) | 大千按鍵映射、聲韻調解析及標點對照 |
| 字典樹 | [trie.h](../engine/include/trie.h) | 詞彙前綴查詢、精確查詢、基礎詞頻與個人權重 |
| 解碼 | [viterbi.h](../engine/include/viterbi.h) | 音節切詞、手選區段約束、詞長及搭配評分 |
| 組字狀態 | [input_state_machine.h](../engine/include/input_state_machine.h) | 游標、音節、literal 字元、候選分頁與模式切換 |
| 詞庫載入 | [dict_loader.h](../engine/include/dict_loader.h) | UTF-8 TSV、中文路徑及二進位快取 |
| 個人學習 | [sync_journal.h](../sync/include/sync_journal.h) | 每實例日誌、累計值合併及壓縮 |
| Windows 整合 | [text_service.cpp](../tsf/text_service.cpp)、[register.cpp](../tsf/register.cpp)、[external_bridge.h](../tsf/external_bridge.h) | TSF 回呼、組字範圍、登錄、游標座標與外部模糊鍵盤 `WM_COPYDATA` 橋接 |
| 候選窗 | [candidate_window.cpp](../ui/candidate_window.cpp) | 無啟用浮窗、多欄繪製、頁碼及繁簡短暫提示 |

## 按鍵到組字

`EimeTextService` 實作 `ITfTextInputProcessor`、`ITfKeyEventSink`、`ITfCompositionSink` 及 `ITfDisplayAttributeProvider`；目前並未實作 `ITfTextInputProcessorEx`。

`OnTestKeyDown` 判斷是否攔截並保存按鍵快照，`OnKeyDown` 盡可能沿用同次事件的內容。Ctrl／Shift 有左右鍵追蹤；此分支也讀取 `GetKeyState` 與 `GetAsyncKeyState`。這些路徑仍需在實體鍵盤、遠端及快速連打情境下測試，mock 不涵蓋所有事件時序。

狀態機有 `Idle`、`Composing`、`CandidateOpen` 三種狀態。完成的音節與插入的標點／英數以槽位保存；literal 槽位可以和注音組字一起移動、刪除及提交。手動選字建立 `PinnedSegment`，候選 Enter 只選字，組字 Enter 才提交文字。

目前版本增加提早聲調補全：僅對未手選鎖定、原音節無精確匹配、補入聲韻後能匹配的情況回填前一槽位。它依賴目前詞庫的有效性判斷，不是任意次序都能修正。

## 解碼與學習評分

`ViterbiDecoder::decode()` 以音節位置與前詞的搭配規則作動態規劃，從 Trie 枚舉前綴候選。一般候選禁止跨越手動鎖定區段，鎖定轉移使用指定文字，無詞庫匹配時以原生注音保底。

一般候選的分數為：

```text
前段分數 + 候選 log_prob + 詞長加成 + 字詞搭配加減分 - 既有詞改寫成本
```

- `log_prob` 已納入個人學習權重。Trie 以 `base_frequency + user_boost × 250000` 計算有效詞頻；不應再把使用者加成當成另一個獨立項目重複相加。
- 長度至少 2 的詞，加成為 `2.2 × (length - 1)`。
- 狀態機只在句尾追加一個音節、前一輪解碼長度吻合時傳入舊分詞。既有多字詞每改一個字扣 1.25 分。重切詞時保留原字即可免扣分，手動鎖定優先。回頭編輯與手動選字直接重新評分。
- `compute_transition_score()` 使用明列的詞語搭配規則，例如「的／得」、「在／再」、「已／以」、「做／作」。每個音節位置分別保留各搭配規則前詞的最佳路徑，以及無搭配規則前詞的最佳路徑，讓後續輸入能翻轉先前的同音選擇。
- 候選窗以替換區段前後相鄰的已組字詞評分，調整同讀音的自動排序。固定順位優先，跨區段仍依長度排列。右鍵上移與下移以當時顯示的同讀音順位為準。

## TSF 編輯與候選窗

組字變化產生包含文字、游標、候選及模式的 `EditSnapshot`，送入 FIFO 佇列。`drain_edit_sessions()` 在宿主允許寫入時套用，世代編號用來排除停用或重新啟用前的過期回呼。

一般組字採 `TF_LS_SOLID` 實線，目標區段採粗實線。文字位置需在 UTF-8、UTF-16 與音節槽位之間轉換。候選窗位置優先參考 TSF 文字範圍，再回退至 Win32 caret 或作用中視窗座標。

候選窗使用 `WS_EX_NOACTIVATE`、`SWP_NOACTIVATE` 與 `WM_MOUSEACTIVATE` 處理避免啟用浮窗；繪圖為 GDI 雙緩衝。目前使用無陰影直角細框、20px 候選字、30px 列高及最多四欄，共用左側序號以減少欄內留白；尚未採 DirectWrite／Direct2D，也沒有深色主題或使用者設定介面。模式提示使用獨立視窗，出現在滑鼠游標上方，由視窗計時器約 1.2 秒後隱藏；不共用候選窗的內容或計時器。窗體大小及高 DPI 顯示仍應實機檢查。

## 外部模糊鍵盤橋接（EIME_ExternalBridge_v1）

[external_bridge.h](../tsf/external_bridge.h) 定義了一套不綁定特定硬體的本機 `WM_COPYDATA` 外部輸入協定（視窗類別 `EIME_ExternalBridge_v1`，並透過 `ChangeWindowMessageFilterEx` 允許非提權宿主接收訊息）。每個啟用 E-IME 的宿主進程於 `EimeTextService::Activate()` 建立 `HWND_MESSAGE` 橋接窗，接受針對目前前景活躍實例的八種指令：`SetZhuyin (1)`、`SetText (2)`、`Commit (3)`、`Cancel (4)`、`Ping (5)`、`Seal (6)`（封裝目前活動外部區段但不提交）、`InsertLiteral (7)`（於游標處插入標點／空格並維持底線組字）與 `QueryState (8)`（回傳 `1=Idle / 2=Composing / 3=CandidateOpen`，供外部鍵盤即時同步選字窗狀態）。

`InputStateMachine` 以**錨定外部區段**（`ext_span_active_`、`ext_span_start_`、`ext_span_len_`）管理外部輸入：`set_external_zhuyin()` 與 `set_external_text()` 皆透過 `splice_external_span()` 在目前 `cursor_idx_` 錨定並僅替換該區段，自動保留區段前後既有未確認音節與 `pins_` 手選鎖定偏移；任何方向鍵／選字／貼上／`Seal`／`InsertLiteral` 都會封裝該區段，讓句中插入、選字後續打、中英混排與跨區段退格全數保持在單一連續底線組字中而不強制提前上屏。

外部輸入呼叫 `set_external_zhuyin()` 時會開啟 `external_fuzzy_mode_` 並切回 `InputMode::Chinese`（於 `reset()` 清除，實體鍵盤路徑完全不受影響）。處於該模式並按 `↓` 展開候選時，`open_candidates_at_cursor()` 會自動以**不同注音讀音分欄**（最多 4 欄、每欄對齊 9 列：第 0 欄為原讀音、若有雙字異調詞則獨立為 `異調詞` 欄、其餘欄位為各異聲調單字欄），並透過 `EditSnapshot::column_headers` 交由 `CandidateWindow` 繪製 `26px` 欄位注音標題列與細垂直分隔線（高亮活躍欄）；使用者選取跨聲調項（`tone_relaxed = true`）時自動略過 `record_learning`，確保精確聲調的學習日誌不被汙染。

## 詞庫與日誌

核心詞庫優先載入 DLL 旁的 `data/core_dict.txt`；安裝器會把它複製至本機版本目錄，避免開機時雲端硬碟尚未掛載而只剩注音。未提供本機詞庫時，沿用 `data-root.txt` 或 DLL 上層 `data/` 的舊路徑。

`data-root.txt` 繼續指向原資料目錄，供選用的 `custom_words.txt` 及 `sync/` 使用；該目錄不可用時，已載入的本機核心詞庫仍可組字。個人資料不搬移、不隨核心詞庫複製。`DictLoader` 使用 `.bin` 作快取；初始化仍有降級處理，因此換機成功須以實際輸出驗證，不能只靠 COM 建立成功判定。

每個 `SyncJournal` 有自己的 writer ID，使用 `device_<hostname>_<writer-id>.delta`：

1. 追加「時間、詞、注音、增量」，成功寫入後才更新本實例權重。
2. 掃描各檔，以每檔各詞的累計值與本實例已套用值比較，只合併增加部分。
3. 未完成換行的紀錄留待下次讀取；壓縮只處理本實例檔案，以暫存檔替換，不以行號判斷進度。
4. 保留舊日誌讀取；不自動刪除歷史 writer 檔案。

外部雲端硬碟負責傳輸；Git 不傳送個人日誌。這個設計不包含雲端帳號登入、衝突副本辨識或日誌重新命名後的去重。

## 建置與部署

私人詞庫與手動順位由 `UserPreferencesStore` 管理，預設位於本機 `%LOCALAPPDATA%/E-IME/user/preferences.tsv`。每次修改取得具路徑識別的跨程序 mutex，重新讀取並合併最新資料，再將完整 UTF-8 快照寫入暫存檔、flush 後替換。詞彙、讀音與序列化格式皆驗證；失敗不更新記憶體狀態，不覆寫損壞原檔。新增詞以 Trie 私人覆蓋層參與解碼，不污染基礎詞頻；私人詞不寫入舊學習日誌，刪除後可完整移除該覆蓋層。固定順位只影響同讀音候選排序，優先於有效詞頻，不改寫原始詞頻或以巨大分數強迫自動組句。

候選右鍵以畫面快照中的原始字詞／注音定位，避免繁簡顯示轉換與延遲 edit session 造成指錯詞。造詞視窗使用原生 Windows 控制項，保留開窗前的組字快照並以 UTF-16 選取範圍帶入字詞與注音。原生 UI 不直接修改宿主文字；回到 TSF 時僅在原 context 與 activation generation 仍相符時排入更新，防止巢狀訊息迴圈切換焦點後寫錯宿主。

CMake 建置 CLI、核心測試、壓力測試、同步回歸、TSF 生命週期／輸入測試及 DLL。COM 的四個標準匯出列於 [eime_tip.def](../tsf/eime_tip.def)；MSVC 使用靜態 CRT 與 UTF-8 原始碼設定，MinGW 靜態連結 C++ runtime。

安裝器將 DLL 與核心詞庫複製到 `%LOCALAPPDATA%\E-IME\versions\<DLL SHA-256>-<詞庫 SHA-256 前 16 碼>/`，核對完整雜湊後再執行 COM／TSF 註冊及使用者覆寫。詞庫內容更新也會建立新版本目錄，不覆寫已載入 DLL 或其他版本資料。目前版本另嘗試加入既有 `zh-Hant*` 語言項目的 `InputMethodTips`，失敗會顯示警告。已開啟的宿主仍持有舊 DLL，更新後需重新開啟。

測試覆蓋與實機限制見 [測試索引](../testbench/README.md)。
