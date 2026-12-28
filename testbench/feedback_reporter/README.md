# E-IME 懸浮選字回報條（方案 A）

採精簡置頂單行條設計，用於在日常打字時低摩擦記錄 E-IME 選字錯誤與真實注音讀音（包含四聲 `ㄍㄜˋ`、輕聲等個人打字習慣），產出可直接對接回歸測試與演算法最佳化 Benchmark 的結構化語料。

## 啟動方式

雙擊 [`啟動_EIME_回報條.cmd`](啟動_EIME_回報條.cmd) 或執行：

```powershell
pythonw testbench/feedback_reporter/app.py
```

- **全域快捷鍵**：`Ctrl+Alt+E` 隨時喚出或隱藏至系統匣。
- **`Esc`**：依序收合歷史 → 收合展開抽屜 → 隱藏至系統匣（組字中按 `Esc` 不誤觸）。

## 兩種回報模式

1. **復現模式（預設，藍色 `復現` 標籤）**：
   - 不必切英文！直接用 **E-IME 中文模式**在頂部輸入框重打一次復現錯字。
   - 僅當**本視窗復現輸入框取得前景焦點**時，才捕獲底層實體大千按鍵（離開視窗完全不錄），自動記錄原始大千鍵序與注音讀音。
   - 按 `Enter` 展開核對抽屜，確認／修改「應為」正確句子後按 `Ctrl+Enter` 儲存。
2. **補錄模式（點擊標籤切換為琥珀色 `補錄`）**：
   - 專治「已被個人學習記住、現場復現不了」的案例：切英文直接照心裡讀音順序輸入大千鍵序（例如 `53g4ek4` → 自動解析 `ㄓˇ ㄕˋ ㄍㄜˋ`），同時即時呼叫純淨版 `eime_cli.exe --decode-stdin` 預覽乾淨詞庫結果。

## 隱私與檔案存放位置

所有使用者回報僅存放於本機私有目錄 `%LOCALAPPDATA%\E-IME\feedback\`，**絕不寫入公開 Git 倉庫**：

- `feedback_cases.jsonl`：完整結構化紀錄（含大千鍵序、注音、實際輸出、乾淨引擎輸出、預期文字、學習狀態與原始按鍵軌跡）。
- `feedback_corpus.tsv`：5 欄格式（`id\tdaqian_keys\texpected\tcategory\tnote`），直接相容 `tests/corpus/regression_sentences.tsv`。
