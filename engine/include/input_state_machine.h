#pragma once

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

#include "zhuyin.h"
#include "trie.h"
#include "viterbi.h"
#include "hanzi_conv.h"
#include "../../sync/include/sync_journal.h"
#include <string>
#include <string_view>
#include <vector>
#include <algorithm>
#include <optional>

namespace eime {

inline void ring_bell() {
    // 預設靜音：避免打字錯誤或按鍵衝突時持續發出系統蜂鳴聲吵到使用者
}

enum class InputMode {
    Chinese, // 中文注音模式 (中)
    English  // 英數直通模式 (英)
};

enum class EngineState {
    Idle,           // 空閒狀態，無組字
    Composing,      // 正在組字（有注音或暫存漢字未送出）
    CandidateOpen   // 候選字視窗展開中
};

enum class SpecialKey {
    LeftArrow,
    RightArrow,
    UpArrow,
    DownArrow,
    Home,
    End,
    PageUp,
    PageDown,
    ShiftToggle,
    CharsetToggle,        // 繁簡切換 (Ctrl + Shift + F)
    CharsetTraditional,   // 切換為繁體 (右 Shift + 右 Ctrl + T)
    CharsetSimplified,    // 切換為簡體 (右 Shift + 右 Ctrl + S)
    Backspace,
    DeleteKey,
    Enter,
    Escape
};

class InputStateMachine {
public:
    static constexpr size_t CANDIDATES_PER_PAGE = 9;

    InputStateMachine(ZhuyinTrie& trie, const ViterbiDecoder& decoder, SyncJournal* journal = nullptr)
        : trie_(trie),
          decoder_(decoder),
          journal_(journal),
          mode_(InputMode::Chinese),
          charset_(OutputCharset::Traditional),
          state_(EngineState::Idle),
          cursor_idx_(0),
          candidate_target_idx_(0),
          candidate_page_(0),
          selected_in_page_(0) {}

    InputMode mode() const { return mode_; }
    OutputCharset charset() const { return charset_; }
    EngineState state() const { return state_; }
    const std::vector<Syllable>& committed_syllables() const { return committed_syllables_; }
    const Syllable& current_syllable() const { return current_syllable_; }
    std::string composition_text() const {
        return (charset_ == OutputCharset::Simplified)
            ? HanziConverter::to_simplified(preview_text_)
            : preview_text_;
    }
    const std::vector<WordCandidate>& all_candidates() const { return candidates_; }
    const std::vector<PinnedSegment>& pinned_segments() const { return pins_; }
    size_t cursor_idx() const { return cursor_idx_; }
    size_t candidate_target_idx() const { return candidate_target_idx_; }
    size_t candidate_page() const { return candidate_page_; }
    size_t selected_in_page() const { return selected_in_page_; }
    WordReading candidate_word(size_t index_in_page) const {
        const size_t index = candidate_page_ * candidates_per_page() + index_in_page;
        return state_ == EngineState::CandidateOpen && index < candidates_.size()
            ? candidate_word_at(index) : WordReading{};
    }
    std::vector<WordReading> candidate_words() const {
        std::vector<WordReading> result;
        if (state_ == EngineState::CandidateOpen) {
            result.reserve(candidates_.size());
            for (size_t i = 0; i < candidates_.size(); ++i) result.push_back(candidate_word_at(i));
        }
        return result;
    }
    std::vector<WordReading> composition_words() const {
        std::vector<WordReading> result;
        for (size_t i = 0; i < last_viterbi_.per_syllable_chars.size(); ++i)
            result.push_back({last_viterbi_.per_syllable_chars[i], reading_for(committed_syllables_, i, 1)});
        return result;
    }
    void refresh_user_preferences() {
        const bool open = state_ == EngineState::CandidateOpen;
        const bool expanded = is_expanded_;
        const auto selected = candidate_word(selected_in_page_);
        update_viterbi();
        if (open) { open_candidates_at_cursor(); is_expanded_ = expanded; focus_candidate(selected); }
    }
    void focus_candidate(const WordReading& word) {
        if (state_ != EngineState::CandidateOpen || word.reading.empty()) return;
        for (size_t i = 0; i < candidates_.size(); ++i) {
            if (candidates_[i].text == word.text && reading_for(committed_syllables_, candidate_starts_[i], candidates_[i].syllable_length) == word.reading) {
                candidate_page_ = i / candidates_per_page(); selected_in_page_ = i % candidates_per_page(); return;
            }
        }
    }

    // 計算游標在 UTF-16 寬字元組字字串中的偏移量
    size_t cursor_utf16_offset() const {
        size_t off = utf16_offset_for_slot(cursor_idx_);
        if (!current_syllable_.is_empty()) {
            off += current_syllable_.symbol_count();
        }
        return off;
    }

    static size_t utf16_length(std::string_view text) {
        size_t offset = 0;
        for (unsigned char ch : text) {
            if ((ch & 0xc0) != 0x80) offset += ch >= 0xf0 ? 2 : 1;
        }
        return offset;
    }

    size_t utf16_offset_for_slot(size_t slot) const {
        size_t offset = 0;
        for (size_t i = 0; i < std::min(slot, last_viterbi_.per_syllable_chars.size()); ++i) {
            auto text = last_viterbi_.per_syllable_chars[i];
            if (charset_ == OutputCharset::Simplified) text = HanziConverter::to_simplified(text);
            offset += utf16_length(text);
        }
        return offset;
    }

    bool is_expanded() const { return is_expanded_; }
    size_t candidates_per_page() const { return is_expanded_ ? 36 : 9; }

    bool is_slot_pinned(size_t slot) const {
        for (const auto& p : pins_) {
            if (slot >= p.start_syllable_idx && slot < p.start_syllable_idx + p.length) return true;
        }
        return false;
    }

    // 取得當前頁面的候選字清單 (未展開 9 個，展開模式 18 個雙欄，若為簡體模式自動轉換輸出顯示)
    std::vector<WordCandidate> current_page_candidates() const {
        std::vector<WordCandidate> page;
        size_t per_page = candidates_per_page();
        size_t start = candidate_page_ * per_page;
        for (size_t i = start; i < std::min(candidates_.size(), start + per_page); ++i) {
            auto cand = candidates_[i];
            if (charset_ == OutputCharset::Simplified) {
                cand.text = HanziConverter::to_simplified(cand.text);
            }
            page.push_back(cand);
        }
        return page;
    }

    std::vector<std::string> current_page_column_headers() const {
        if (candidate_column_headers_.empty()) return {};
        const size_t cols_per_page = is_expanded_ ? 4 : 1;
        const size_t start = candidate_page_ * cols_per_page;
        std::vector<std::string> out;
        for (size_t i = start; i < std::min(candidate_column_headers_.size(), start + cols_per_page); ++i) {
            out.push_back(candidate_column_headers_[i]);
        }
        return out;
    }

    size_t total_candidate_pages() const {
        if (candidates_.empty()) return 0;
        size_t per_page = candidates_per_page();
        return (candidates_.size() + per_page - 1) / per_page;
    }

    // 切換繁體/簡體中文輸出模式 (Ctrl + Shift + F)
    void toggle_charset() {
        charset_ = (charset_ == OutputCharset::Traditional)
            ? OutputCharset::Simplified
            : OutputCharset::Traditional;
    }

    void set_charset(OutputCharset cs) {
        charset_ = cs;
    }

    // 切換中/英模式 (對應單擊 Shift)
    void toggle_mode(std::string& out_commit_text) {
        out_commit_text.clear();
        // Selecting a Chinese candidate takes precedence over a stray Shift.
        // Keep the page/highlight intact so the next digit/Enter still selects.
        if (state_ == EngineState::CandidateOpen) return;
        // A mode change keeps resolved text/literals and discards only pending phonetics.
        current_syllable_ = Syllable{};
        component_order_.clear();
        candidates_.clear();
        candidate_starts_.clear();
        state_ = committed_syllables_.empty() ? EngineState::Idle : EngineState::Composing;
        mode_ = (mode_ == InputMode::Chinese) ? InputMode::English : InputMode::Chinese;
    }

    void set_mode(InputMode m) {
        mode_ = m;
    }

    // 處理特殊功能鍵与方向鍵 (MS-IME 游標改字與選字導航)
    bool process_special_key(SpecialKey key, std::string& out_commit_text) {
        out_commit_text.clear();
        seal_external_span();

        if (key == SpecialKey::ShiftToggle) {
            toggle_mode(out_commit_text);
            return true;
        }

        if (key == SpecialKey::CharsetToggle) {
            toggle_charset();
            return true;
        }

        if (key == SpecialKey::CharsetTraditional) {
            set_charset(OutputCharset::Traditional);
            update_viterbi();
            return true;
        }

        if (key == SpecialKey::CharsetSimplified) {
            set_charset(OutputCharset::Simplified);
            update_viterbi();
            return true;
        }

        if (state_ == EngineState::Idle) {
            return false;
        }

        // 若正在輸入半個注音音節，先將其閉合為一聲以便移動游標或展開選字
        auto flush_pending_syllable = [&]() {
            if (!current_syllable_.is_empty()) {
                if (current_syllable_.tone == Tone::None) {
                    current_syllable_.tone = Tone::Tone1;
                }
                insert_completed_syllable(current_syllable_);
                current_syllable_ = Syllable{};
                component_order_.clear();
                update_viterbi();
            }
        };

        if (state_ == EngineState::CandidateOpen) {
            auto page_cands = current_page_candidates();
            auto col_nonempty_end = [&](size_t col) -> size_t {
                size_t col_start = col * 9;
                size_t col_end = std::min(col_start + 9, page_cands.size());
                while (col_end > col_start && page_cands[col_end - 1].text.empty()) {
                    --col_end;
                }
                return col_end;
            };
            auto first_nonempty_in_page = [&](const std::vector<WordCandidate>& cands) -> size_t {
                for (size_t i = 0; i < cands.size(); ++i) {
                    if (!cands[i].text.empty()) return i;
                }
                return 0;
            };
            switch (key) {
                case SpecialKey::DownArrow: {
                    if (is_expanded_) {
                        size_t col = selected_in_page_ / 9;
                        size_t col_start = col * 9;
                        size_t col_end = col_nonempty_end(col);
                        if (selected_in_page_ + 1 < col_end) {
                            selected_in_page_++;
                        } else {
                            selected_in_page_ = col_start;
                        }
                    } else {
                        if (selected_in_page_ + 1 < page_cands.size() && !page_cands[selected_in_page_ + 1].text.empty()) {
                            selected_in_page_++;
                        } else {
                            size_t total_pages = total_candidate_pages();
                            if (total_pages > 1) {
                                candidate_page_ = (candidate_page_ + 1) % total_pages;
                            }
                            selected_in_page_ = first_nonempty_in_page(current_page_candidates());
                        }
                    }
                    return true;
                }
                case SpecialKey::UpArrow: {
                    if (is_expanded_) {
                        size_t col = selected_in_page_ / 9;
                        size_t col_start = col * 9;
                        size_t col_end = col_nonempty_end(col);
                        if (selected_in_page_ > col_start) {
                            selected_in_page_--;
                        } else {
                            selected_in_page_ = (col_end > col_start) ? (col_end - 1) : col_start;
                        }
                    } else {
                        if (selected_in_page_ > 0) {
                            selected_in_page_--;
                        } else {
                            size_t total_pages = total_candidate_pages();
                            if (total_pages > 1) {
                                candidate_page_ = (candidate_page_ + total_pages - 1) % total_pages;
                            }
                            auto prev_cands = current_page_candidates();
                            size_t end = prev_cands.size();
                            while (end > 0 && prev_cands[end - 1].text.empty()) --end;
                            selected_in_page_ = end == 0 ? 0 : end - 1;
                        }
                    }
                    return true;
                }
                case SpecialKey::RightArrow: {
                    if (!is_expanded_) {
                        if (candidates_.size() > 9) {
                            is_expanded_ = true;
                            auto exp_cands = current_page_candidates();
                            size_t target = (selected_in_page_ % 9) + 9;
                            if (target < exp_cands.size() && !exp_cands[target].text.empty()) {
                                selected_in_page_ = target;
                            } else if (exp_cands.size() > 9) {
                                size_t end = exp_cands.size();
                                while (end > 9 && exp_cands[end - 1].text.empty()) --end;
                                if (end > 9) selected_in_page_ = end - 1;
                            }
                        }
                        return true;
                    }
                    // 已展開模式：4 欄橫向切換（自動跳過空佔位欄）
                    size_t cur_col = selected_in_page_ / 9;
                    size_t row = selected_in_page_ % 9;
                    size_t next_col = cur_col + 1;
                    while (next_col < 4 && col_nonempty_end(next_col) <= next_col * 9) {
                        ++next_col;
                    }
                    if (next_col < 4) {
                        size_t col_end = col_nonempty_end(next_col);
                        size_t target = next_col * 9 + row;
                        selected_in_page_ = (target < col_end) ? target : (col_end - 1);
                    } else {
                        size_t total_pages = total_candidate_pages();
                        if (total_pages > 1) {
                            candidate_page_ = (candidate_page_ + 1) % total_pages;
                            auto next_cands = current_page_candidates();
                            size_t col0_end = std::min<size_t>(9, next_cands.size());
                            while (col0_end > 0 && next_cands[col0_end - 1].text.empty()) --col0_end;
                            selected_in_page_ = col0_end > 0 ? std::min(row, col0_end - 1) : first_nonempty_in_page(next_cands);
                        } else if (!candidate_column_headers_.empty()) {
                            // 單頁分組模式：在最右欄按右鍵循環回第 0 欄
                            size_t col0_end = col_nonempty_end(0);
                            if (col0_end > 0) selected_in_page_ = std::min(row, col0_end - 1);
                        }
                    }
                    return true;
                }
                case SpecialKey::LeftArrow: {
                    if (!is_expanded_) {
                        if (candidate_page_ > 0) {
                            candidate_page_--;
                            selected_in_page_ = first_nonempty_in_page(current_page_candidates());
                        }
                        return true;
                    }
                    // 已展開模式：4 欄橫向切換（自動跳過空佔位欄）
                    size_t cur_col = selected_in_page_ / 9;
                    size_t row = selected_in_page_ % 9;
                    size_t prev_col = cur_col;
                    bool found_prev = false;
                    while (prev_col > 0) {
                        --prev_col;
                        if (col_nonempty_end(prev_col) > prev_col * 9) {
                            found_prev = true;
                            break;
                        }
                    }
                    if (found_prev) {
                        size_t col_end = col_nonempty_end(prev_col);
                        size_t target = prev_col * 9 + row;
                        selected_in_page_ = (target < col_end) ? target : (col_end - 1);
                    } else {
                        if (candidate_page_ > 0) {
                            candidate_page_--;
                            auto prev_cands = current_page_candidates();
                            size_t last_col = 3;
                            while (last_col > 0) {
                                size_t s = last_col * 9;
                                if (s < prev_cands.size() && !prev_cands[s].text.empty()) break;
                                --last_col;
                            }
                            size_t col_end = std::min(last_col * 9 + 9, prev_cands.size());
                            while (col_end > last_col * 9 && prev_cands[col_end - 1].text.empty()) --col_end;
                            size_t target = last_col * 9 + row;
                            selected_in_page_ = col_end > last_col * 9 ? std::min(target, col_end - 1) : first_nonempty_in_page(prev_cands);
                        } else if (candidate_column_headers_.empty()) {
                            is_expanded_ = false;
                            selected_in_page_ = row;
                        } else {
                            // 單頁分組模式：第 0 欄按左鍵循環到最右有資料的欄位
                            size_t last_col = 3;
                            while (last_col > 0 && col_nonempty_end(last_col) <= last_col * 9) --last_col;
                            size_t col_end = col_nonempty_end(last_col);
                            if (col_end > last_col * 9) {
                                size_t target = last_col * 9 + row;
                                selected_in_page_ = std::min(target, col_end - 1);
                            }
                        }
                    }
                    return true;
                }
                case SpecialKey::PageDown: {
                    size_t total_pages = total_candidate_pages();
                    if (total_pages > 1) {
                        candidate_page_ = (candidate_page_ + 1) % total_pages;
                        selected_in_page_ = first_nonempty_in_page(current_page_candidates());
                    }
                    return true;
                }
                case SpecialKey::PageUp: {
                    size_t total_pages = total_candidate_pages();
                    if (total_pages > 1) {
                        candidate_page_ = (candidate_page_ + total_pages - 1) % total_pages;
                        selected_in_page_ = first_nonempty_in_page(current_page_candidates());
                    }
                    return true;
                }
                case SpecialKey::Escape:
                    state_ = EngineState::Composing;
                    candidates_.clear();
                    candidate_starts_.clear();
                    candidate_tone_relaxed_.clear();
                    candidate_column_headers_.clear();
                    candidate_page_ = 0;
                    selected_in_page_ = 0;
                    return true;
                case SpecialKey::Enter:
                    select_candidate_in_current_page(selected_in_page_);
                    return true;
                default:
                    break;
            }
        }

        // 組字狀態下的游標控制
        switch (key) {
            case SpecialKey::LeftArrow:
                flush_pending_syllable();
                if (cursor_idx_ > 0) cursor_idx_--;
                return true;
            case SpecialKey::RightArrow:
                flush_pending_syllable();
                if (cursor_idx_ < committed_syllables_.size()) cursor_idx_++;
                return true;
            case SpecialKey::Home:
                flush_pending_syllable();
                cursor_idx_ = 0;
                return true;
            case SpecialKey::End:
                flush_pending_syllable();
                cursor_idx_ = committed_syllables_.size();
                return true;
            case SpecialKey::DownArrow:
                flush_pending_syllable();
                open_candidates_at_cursor();
                return true;
            case SpecialKey::Backspace:
                handle_backspace();
                return true;
            case SpecialKey::DeleteKey:
                handle_delete();
                return true;
            case SpecialKey::Enter:
                commit_current_composition(out_commit_text);
                return true;
            case SpecialKey::Escape:
                reset();
                return true;
            default:
                break;
        }
        return false;
    }

    // 處理 Ctrl + 標點符號 (例如 Ctrl+, 輸出全形「，」)
    bool process_ctrl_punctuation(char c, std::string& out_commit_text) {
        out_commit_text.clear();
        if (mode_ != InputMode::Chinese) return false;

        auto punct = ZhuyinParser::map_chinese_punctuation(c);
        if (!punct.has_value()) return false;

        return process_literal(punct.value(), out_commit_text);
    }

    bool process_literal(const std::string& text, std::string& out_commit_text) {
        out_commit_text.clear();
        seal_external_span();
        if (text.empty()) return false;
        if (!current_syllable_.is_empty()) {
            if (current_syllable_.tone == Tone::None) current_syllable_.tone = Tone::Tone1;
            insert_completed_syllable(current_syllable_);
            current_syllable_ = Syllable{};
            component_order_.clear();
        }
        candidates_.clear();
        candidate_starts_.clear();
        for (const auto& ch : ViterbiDecoder::split_utf8_chars(text)) {
            insert_completed_syllable(Syllable{});
            literal_texts_[cursor_idx_ - 1] = ch;
        }
        update_viterbi();
        state_ = EngineState::Composing;
        return true;
    }

    // 處理組字中貼上 (Ctrl+V)：
    // 單行短文字直接插入當前組字游標處；多行或長文字則在游標處拼接並一次提交，
    // 同時透過 out_commit_caret_utf16 保留貼上結尾的精確游標位置。
    bool process_paste(
        const std::string& text,
        std::string& out_commit_text,
        std::optional<size_t>& out_commit_caret_utf16
    ) {
        out_commit_text.clear();
        out_commit_caret_utf16.reset();
        seal_external_span();
        if (state_ == EngineState::Idle || text.empty()) return false;

        const bool has_newline = text.find('\n') != std::string::npos || text.find('\r') != std::string::npos;
        const auto chars = has_newline ? std::vector<std::string>{} : ViterbiDecoder::split_utf8_chars(text);
        if (!has_newline && chars.size() <= 256) {
            return process_literal(text, out_commit_text);
        }

        if (!current_syllable_.is_empty()) {
            if (current_syllable_.tone == Tone::None) current_syllable_.tone = Tone::Tone1;
            insert_completed_syllable(current_syllable_);
            current_syllable_ = Syllable{};
            component_order_.clear();
            update_viterbi();
        }

        const size_t split = std::min(cursor_idx_, last_viterbi_.per_syllable_chars.size());
        std::string left, right;
        for (size_t i = 0; i < split; ++i) left += last_viterbi_.per_syllable_chars[i];
        for (size_t i = split; i < last_viterbi_.per_syllable_chars.size(); ++i) right += last_viterbi_.per_syllable_chars[i];
        if (charset_ == OutputCharset::Simplified) {
            left = HanziConverter::to_simplified(left);
            right = HanziConverter::to_simplified(right);
        }
        out_commit_text = left + text + right;
        out_commit_caret_utf16 = utf16_length(left) + utf16_length(text);
        reset();
        return true;
    }

    // 處理一般字元按鍵輸入
    bool process_key(char c, std::string& out_commit_text) {
        out_commit_text.clear();
        seal_external_span();

        // 英文模式下直接放行所有按鍵給宿主程式
        if (mode_ == InputMode::English) {
            if (state_ != EngineState::Idle) {
                if (c == '\r' || c == '\n') return process_special_key(SpecialKey::Enter, out_commit_text);
                if (c == 27) return process_special_key(SpecialKey::Escape, out_commit_text);
                if (c == '\b' || c == 127) return process_special_key(SpecialKey::Backspace, out_commit_text);
            }
            return state_ != EngineState::Idle && c >= ' ' ? process_literal(std::string(1, c), out_commit_text) : false;
        }

        // 1. 選字清單展開狀態
        if (state_ == EngineState::CandidateOpen) {
            if (c >= '1' && c <= '9') {
                size_t base = is_expanded_ ? (selected_in_page_ / 9) * 9 : 0;
                size_t idx = base + static_cast<size_t>(c - '1');
                if (select_candidate_in_current_page(idx)) {
                    return true;
                }
            } else if (c == 27) { // ESC
                return process_special_key(SpecialKey::Escape, out_commit_text);
            } else if (c == ' ') {
                return process_literal(" ", out_commit_text);
            } else if (c == '\r' || c == '\n') {
                return select_candidate_in_current_page(selected_in_page_);
            }
        }

        // 2. 控制字元：Enter / Esc / Backspace
        if (c == '\r' || c == '\n') {
            return process_special_key(SpecialKey::Enter, out_commit_text);
        }
        if (c == 27) {
            return process_special_key(SpecialKey::Escape, out_commit_text);
        }
        if (c == '\b' || c == 127) {
            return process_special_key(SpecialKey::Backspace, out_commit_text);
        }

        // 3. 支援前導符號鍵 (`) 與直接引號 [`] / [\]
        if (leader_punct_) {
            leader_punct_ = false;
            if (c == '`' || c == '~') return process_literal("`", out_commit_text);
            auto punct = ZhuyinParser::map_chinese_punctuation(c);
            if (punct.has_value()) {
                return process_literal(punct.value(), out_commit_text);
            }
        } else if (c == '`') {
            leader_punct_ = true;
            return true;
        }

        if (c == '[' || c == ']') {
            auto punct = ZhuyinParser::map_chinese_punctuation(c);
            if (punct.has_value()) {
                return process_literal(punct.value(), out_commit_text);
            }
        }

        // 4. 大千注音鍵處理
        if (ZhuyinParser::is_daqian_key(c)) {
            auto km = ZhuyinParser::map_key(c);

            // 空閒狀態下按空白鍵 -> 放行正常空格
            if (c == ' ' && state_ == EngineState::Idle) {
                return false;
            }

            // 聲調鍵 (6:ˊ, 3:ˇ, 4:ˋ, 7:˙, Space:一聲)
            if (km.category == ZhuyinParser::KeyMapping::Category::Tone) {
                if (!current_syllable_.is_empty()) {
                    current_syllable_.tone = km.tone;
                    insert_completed_syllable(current_syllable_);
                    current_syllable_ = Syllable{};
                    component_order_.clear();
                    update_viterbi();
                    state_ = EngineState::Composing;
                    return true;
                } else if (c == ' ' && !committed_syllables_.empty()) {
                    return process_literal(" ", out_commit_text);
                } else if (c != ' ') {
                    // 若當前音節為空，但游標前有音節：支援重複按聲調或修正聲調！
                    if (cursor_idx_ > 0 && cursor_idx_ <= committed_syllables_.size() &&
                        !is_slot_pinned(cursor_idx_ - 1) && literal_texts_[cursor_idx_ - 1].empty()) {
                        auto& prev = committed_syllables_[cursor_idx_ - 1];
                        if (prev.tone != km.tone) {
                            prev.tone = km.tone;
                            update_viterbi();
                        }
                        state_ = EngineState::Composing;
                        return true;
                    }
                    // 空音節按下聲調鍵 (3:ˇ, 4:ˋ, 6:ˊ, 7:˙) -> 視為無效按鍵，響鈴並攔截 (符合微軟新注音規範)
                    ring_bell();
                    return true;
                }
            }

            // Each category occupies one slot. Re-entering it corrects that
            // slot, even when all three slots are occupied. Backspace removes
            // the most recently edited slot, without restoring the typo.
            auto set_component = [&](std::string& slot) {
                slot = km.symbol;
                component_order_.erase(std::remove(component_order_.begin(), component_order_.end(), km.category),
                    component_order_.end());
                component_order_.push_back(km.category);
                state_ = EngineState::Composing;
            };

            // 聲母 (21)
            if (km.category == ZhuyinParser::KeyMapping::Category::Consonant) {
                set_component(current_syllable_.consonant);
                return true;
            }

            // 介音 (ㄧㄨㄩ)
            if (km.category == ZhuyinParser::KeyMapping::Category::Medial) {
                // 激進修正：若音調按早了 (例如 ㄉ + ˋ + ㄧ -> ㄉㄧˋ)，吸收介音至前一音節
                // 注意：只有在前一音節不是有效音節時才允許補全，絕對不可破壞已完成的有效單字（如 ㄘˋ 次）
                if (current_syllable_.is_empty() && cursor_idx_ > 0 && cursor_idx_ <= committed_syllables_.size() &&
                    !is_slot_pinned(cursor_idx_ - 1) && literal_texts_[cursor_idx_ - 1].empty()) {
                    auto& prev = committed_syllables_[cursor_idx_ - 1];
                    if (prev.tone != Tone::None && prev.medial.empty() && prev.rhyme.empty()) {
                        Syllable test_syl = prev;
                        test_syl.medial = km.symbol;
                        if (trie_.lookup_exact({prev}).empty() && !trie_.lookup_exact({test_syl}).empty()) {
                            prev.medial = km.symbol;
                            update_viterbi();
                            state_ = EngineState::Composing;
                            return true;
                        }
                    }
                }
                set_component(current_syllable_.medial);
                return true;
            }

            // 韻母 (13)
            if (km.category == ZhuyinParser::KeyMapping::Category::Rhyme) {
                // 激進修正：若音調按早了 (例如 ㄉ + ˋ + ㄠ -> ㄉㄠˋ)，吸收韻母至前一音節
                // 注意：只有在前一音節不是有效音節時才允許補全，絕對不可破壞已完成的有效單字（如 ㄘˋ 次）
                if (current_syllable_.is_empty() && cursor_idx_ > 0 && cursor_idx_ <= committed_syllables_.size() &&
                    !is_slot_pinned(cursor_idx_ - 1) && literal_texts_[cursor_idx_ - 1].empty()) {
                    auto& prev = committed_syllables_[cursor_idx_ - 1];
                    if (prev.tone != Tone::None && prev.rhyme.empty()) {
                        Syllable test_syl = prev;
                        test_syl.rhyme = km.symbol;
                        if (trie_.lookup_exact({prev}).empty() && !trie_.lookup_exact({test_syl}).empty()) {
                            prev.rhyme = km.symbol;
                            update_viterbi();
                            state_ = EngineState::Composing;
                            return true;
                        }
                    }
                }
                set_component(current_syllable_.rhyme);
                return true;
            }
        }

        // Keep non-Zhuyin printable ASCII in the same editable buffer.
        if (c >= ' ' && c <= '~') return process_literal(std::string(1, c), out_commit_text);
        return false;
    }

    // 取得含游標指示器的組字顯示字串 (例如："今天|天氣" 或 "今天[ㄊㄧㄢ]")
    std::string get_display_line_with_cursor() const {
        if (committed_syllables_.empty() && current_syllable_.is_empty()) {
            return "";
        }

        std::string out;
        for (size_t i = 0; i <= last_viterbi_.per_syllable_chars.size(); ++i) {
            if (i == cursor_idx_) out += current_syllable_.is_empty() ? "|" : "[" + current_syllable_.to_string() + "]";
            if (i == last_viterbi_.per_syllable_chars.size()) break;
            std::string ch = last_viterbi_.per_syllable_chars[i];
            if (charset_ == OutputCharset::Simplified) {
                ch = HanziConverter::to_simplified(ch);
            }
            out += ch;
        }
        return out;
    }

    std::string get_display_line() const {
        if (committed_syllables_.empty()) {
            return current_syllable_.to_string();
        }
        std::string res;
        for (size_t i = 0; i < last_viterbi_.per_syllable_chars.size(); ++i) {
            if (i == cursor_idx_ && !current_syllable_.is_empty()) {
                res += current_syllable_.to_string();
            }
            std::string ch = last_viterbi_.per_syllable_chars[i];
            if (charset_ == OutputCharset::Simplified) {
                ch = HanziConverter::to_simplified(ch);
            }
            res += ch;
        }
        if (cursor_idx_ >= last_viterbi_.per_syllable_chars.size() && !current_syllable_.is_empty()) {
            res += current_syllable_.to_string();
        }
        return res;
    }

    void reset() {
        appended_syllable_ = false;
        external_fuzzy_mode_ = false;
        ext_span_active_ = false;
        ext_span_start_ = 0;
        ext_span_len_ = 0;
        state_ = EngineState::Idle;
        committed_syllables_.clear();
        literal_texts_.clear();
        current_syllable_ = Syllable{};
        component_order_.clear();
        pins_.clear();
        preview_text_.clear();
        last_viterbi_ = ViterbiResult{};
        candidates_.clear();
        candidate_starts_.clear();
        candidate_tone_relaxed_.clear();
        candidate_column_headers_.clear();
        cursor_idx_ = 0;
        candidate_target_idx_ = 0;
        candidate_page_ = 0;
        selected_in_page_ = 0;
        is_expanded_ = false;
    }

    // 封裝目前正在同步中的外部模糊區段，保留整句組字與已鎖定選字（不提交），
    // 讓接下來的方向鍵移動、選字、貼上、插入標點或切中英都能在同一組字區無縫接續。
    void seal_external_span() {
        ext_span_active_ = false;
        ext_span_start_ = 0;
        ext_span_len_ = 0;
    }

    // 外部輸入裝置（如模糊觸控鍵盤）於游標處錨定並同步即時注音音節流與未閉合殘留注音，
    // 僅替換當前活動區段 [ext_span_start_, ext_span_start_ + ext_span_len_)，
    // 完整保留周圍既有未確認組字與手選鎖定，由 E-IME 主線 Viterbi 進行整句語境解碼。
    bool set_external_zhuyin(std::string_view completed_zhuyin, std::string_view pending_zhuyin) {
        auto syls = ZhuyinParser::parse_multi_syllables(completed_zhuyin);
        auto pend = ZhuyinParser::parse_pending_zhuyin(pending_zhuyin);
        std::vector<std::string> lits(syls.size(), std::string{});
        return splice_external_span(std::move(syls), std::move(lits), pend, true);
    }

    // 外部輸入裝置於游標處錨定並同步即時純文字組字預覽（如模糊英文、語音或手寫），
    // 不強制提交既有的中文底線組字，可於句中無縫中英混排。
    bool set_external_text(std::string_view text) {
        std::vector<Syllable> syls;
        std::vector<std::string> lits;
        for (const auto& ch : ViterbiDecoder::split_utf8_chars(std::string(text))) {
            syls.push_back(Syllable{});
            lits.push_back(ch);
        }
        return splice_external_span(std::move(syls), std::move(lits), Syllable{}, false);
    }

    // 外部輸入裝置在組字游標處直接插入標點／空格等字面字元，保持底線組字不斷開。
    bool insert_external_literal(std::string_view text) {
        if (text.empty()) return false;
        seal_external_span();
        external_fuzzy_mode_ = true;
        std::string dummy;
        return process_literal(std::string(text), dummy);
    }

    // 外部輸入裝置提交組字：override_text 為空時直接提交 E-IME 當前解碼結果；
    // 非空時提交指定候選文字並乾淨結束底線組字。
    bool commit_external(std::string& out_commit_text, std::string_view override_text = {}) {
        out_commit_text.clear();
        if (!override_text.empty()) {
            std::string raw(override_text);
            out_commit_text = (charset_ == OutputCharset::Simplified)
                ? HanziConverter::to_simplified(raw)
                : raw;
            reset();
            return true;
        }
        if (state_ == EngineState::Idle) {
            return false;
        }
        commit_current_composition(out_commit_text);
        return true;
    }

    bool cancel_external() {
        if (state_ == EngineState::Idle) {
            return false;
        }
        reset();
        return true;
    }

private:
    ZhuyinTrie& trie_;
    const ViterbiDecoder& decoder_;
    SyncJournal* journal_;

    InputMode mode_;
    OutputCharset charset_;
    EngineState state_;

    std::vector<Syllable> committed_syllables_;
    // Literal slots share cursor positions with syllables and are pinned during decoding.
    std::vector<std::string> literal_texts_;
    Syllable current_syllable_;
    std::vector<ZhuyinParser::KeyMapping::Category> component_order_;
    std::vector<PinnedSegment> pins_;

    ViterbiResult last_viterbi_;
    std::string preview_text_;
    std::vector<WordCandidate> candidates_;
    std::vector<size_t> candidate_starts_;
    std::vector<bool> candidate_tone_relaxed_;
    std::vector<std::string> candidate_column_headers_;

    size_t cursor_idx_;
    size_t candidate_target_idx_;
    size_t candidate_page_;
    size_t selected_in_page_;
    bool is_expanded_ = false;
    bool leader_punct_ = false;
    bool appended_syllable_ = false;
    bool external_fuzzy_mode_ = false;
    bool ext_span_active_ = false;
    size_t ext_span_start_ = 0;
    size_t ext_span_len_ = 0;

    bool splice_external_span(
        std::vector<Syllable> new_syls,
        std::vector<std::string> new_lits,
        const Syllable& pend,
        bool force_chinese_mode
    ) {
        if (!ext_span_active_) {
            if (new_syls.empty() && pend.is_empty()) {
                if (committed_syllables_.empty() && current_syllable_.is_empty()) {
                    reset();
                }
                return true;
            }
            if (!current_syllable_.is_empty()) {
                if (current_syllable_.tone == Tone::None) current_syllable_.tone = Tone::Tone1;
                insert_completed_syllable(current_syllable_);
                current_syllable_ = Syllable{};
                component_order_.clear();
            }
            ext_span_start_ = std::min(cursor_idx_, committed_syllables_.size());
            ext_span_len_ = 0;
            ext_span_active_ = true;
        }

        const size_t span_start = std::min(ext_span_start_, committed_syllables_.size());
        const size_t old_len = std::min(ext_span_len_, committed_syllables_.size() - span_start);
        const size_t span_end = span_start + old_len;
        const size_t new_len = new_syls.size();
        const std::ptrdiff_t delta = static_cast<std::ptrdiff_t>(new_len) - static_cast<std::ptrdiff_t>(old_len);

        // Preserve all pinned words outside the active external span; only drop pins that
        // overlap [span_start, span_end) or strictly straddle a zero-length insertion point.
        pins_.erase(
            std::remove_if(pins_.begin(), pins_.end(), [&](const PinnedSegment& p) {
                const size_t p_end = p.start_syllable_idx + p.length;
                if (old_len == 0) {
                    return (p.start_syllable_idx < span_start && p_end > span_start);
                }
                return (p.start_syllable_idx < span_end && p_end > span_start);
            }),
            pins_.end()
        );
        if (delta != 0) {
            for (auto& p : pins_) {
                if (p.start_syllable_idx >= span_end) {
                    p.start_syllable_idx = static_cast<size_t>(static_cast<std::ptrdiff_t>(p.start_syllable_idx) + delta);
                }
            }
        }

        if (old_len > 0) {
            committed_syllables_.erase(
                committed_syllables_.begin() + static_cast<std::ptrdiff_t>(span_start),
                committed_syllables_.begin() + static_cast<std::ptrdiff_t>(span_end)
            );
            literal_texts_.erase(
                literal_texts_.begin() + static_cast<std::ptrdiff_t>(span_start),
                literal_texts_.begin() + static_cast<std::ptrdiff_t>(span_end)
            );
        }
        if (new_len > 0) {
            committed_syllables_.insert(
                committed_syllables_.begin() + static_cast<std::ptrdiff_t>(span_start),
                new_syls.begin(),
                new_syls.end()
            );
            literal_texts_.insert(
                literal_texts_.begin() + static_cast<std::ptrdiff_t>(span_start),
                new_lits.begin(),
                new_lits.end()
            );
        }

        appended_syllable_ = false;
        candidates_.clear();
        candidate_starts_.clear();
        candidate_tone_relaxed_.clear();
        candidate_column_headers_.clear();
        candidate_target_idx_ = 0;
        candidate_page_ = 0;
        selected_in_page_ = 0;
        is_expanded_ = false;

        current_syllable_ = pend;
        component_order_.clear();
        if (!current_syllable_.consonant.empty()) component_order_.push_back(ZhuyinParser::KeyMapping::Category::Consonant);
        if (!current_syllable_.medial.empty()) component_order_.push_back(ZhuyinParser::KeyMapping::Category::Medial);
        if (!current_syllable_.rhyme.empty()) component_order_.push_back(ZhuyinParser::KeyMapping::Category::Rhyme);

        ext_span_start_ = span_start;
        ext_span_len_ = new_len;
        cursor_idx_ = span_start + new_len;

        if (new_len == 0 && pend.is_empty()) {
            ext_span_active_ = false;
            if (committed_syllables_.empty()) {
                reset();
                return true;
            }
            update_viterbi();
            state_ = EngineState::Composing;
            return true;
        }

        external_fuzzy_mode_ = true;
        if (force_chinese_mode) {
            mode_ = InputMode::Chinese;
        }
        update_viterbi();
        state_ = EngineState::Composing;
        return true;
    }

    void insert_completed_syllable(const Syllable& s) {
        appended_syllable_ = cursor_idx_ == committed_syllables_.size();
        // 若在鎖定區段內部插入音節/符號，移除該鎖定避免索引錯亂
        pins_.erase(
            std::remove_if(pins_.begin(), pins_.end(), [&](const PinnedSegment& p) {
                return (p.start_syllable_idx < cursor_idx_ && p.start_syllable_idx + p.length > cursor_idx_);
            }),
            pins_.end()
        );
        // 若在句子中間插入音節，把後方鎖定區段的索引往後平移
        for (auto& p : pins_) {
            if (p.start_syllable_idx >= cursor_idx_) {
                p.start_syllable_idx++;
            }
        }
        committed_syllables_.insert(
            committed_syllables_.begin() + static_cast<std::ptrdiff_t>(cursor_idx_),
            s
        );
        literal_texts_.insert(literal_texts_.begin() + static_cast<std::ptrdiff_t>(cursor_idx_), std::string{});
        cursor_idx_++;
    }

    void update_viterbi() {
        const bool extending = appended_syllable_ && cursor_idx_ == committed_syllables_.size() &&
            last_viterbi_.per_syllable_chars.size() + 1 == committed_syllables_.size();
        appended_syllable_ = false;
        if (committed_syllables_.empty()) {
            preview_text_.clear();
            last_viterbi_ = ViterbiResult{};
            return;
        }
        auto all_pins = pins_;
        for (size_t i = 0; i < literal_texts_.size(); ++i) {
            if (!literal_texts_[i].empty()) all_pins.push_back({i, 1, literal_texts_[i]});
        }
        last_viterbi_ = extending
            ? decoder_.decode(committed_syllables_, all_pins, last_viterbi_.words)
            : decoder_.decode(committed_syllables_, all_pins);
        preview_text_ = last_viterbi_.full_sentence;
    }

    void open_candidates_at_cursor() {
        if (committed_syllables_.empty()) return;

        // 若游標在句尾 (cursor_idx_ == size)，預設針對最後一個字/詞展開選字；
        // 若使用者已按左方向鍵將游標移至第 k 個字，則針對位置 k 展開選字！
        if (cursor_idx_ < committed_syllables_.size()) {
            candidate_target_idx_ = cursor_idx_;
        } else {
            candidate_target_idx_ = committed_syllables_.size() - 1;
        }

        if (!literal_texts_[candidate_target_idx_].empty()) {
            auto punct_cands = ZhuyinParser::get_punctuation_candidates(literal_texts_[candidate_target_idx_]);
            if (!punct_cands.empty()) {
                candidates_.clear();
                candidate_starts_.clear();
                candidate_tone_relaxed_.clear();
                for (const auto& pc : punct_cands) {
                    WordCandidate wc;
                    wc.text = pc;
                    wc.syllable_length = 1;
                    wc.log_prob = 0.0;
                    candidates_.push_back(wc);
                    candidate_starts_.push_back(candidate_target_idx_);
                    candidate_tone_relaxed_.push_back(false);
                }
                candidate_page_ = 0;
                selected_in_page_ = 0;
                is_expanded_ = false;
                state_ = EngineState::CandidateOpen;
            }
            return;
        }

        candidates_ = trie_.lookup_prefixes(committed_syllables_, candidate_target_idx_, true);
        candidate_starts_.assign(candidates_.size(), candidate_target_idx_);
        candidate_tone_relaxed_.assign(candidates_.size(), false);

        // Include phrases ending here, even when the whole sentence is not a
        // dictionary entry. Preserve longest-first and descending frequency.
        if (cursor_idx_ == committed_syllables_.size() && committed_syllables_.size() > 1) {
            size_t segment_start = candidate_target_idx_;
            while (segment_start > 0 && literal_texts_[segment_start - 1].empty()) --segment_start;
            std::vector<WordCandidate> phrases;
            std::vector<size_t> starts;
            for (size_t start = segment_start; start < candidate_target_idx_; ++start) {
                std::vector<Syllable> segment(committed_syllables_.begin() + static_cast<std::ptrdiff_t>(start), committed_syllables_.end());
                for (const auto& candidate : trie_.lookup_exact(segment)) {
                    if (std::none_of(phrases.begin(), phrases.end(), [&](const WordCandidate& c) { return c.text == candidate.text; })) {
                        phrases.push_back(candidate);
                        starts.push_back(start);
                    }
                }
            }
            candidates_.insert(candidates_.begin(), phrases.begin(), phrases.end());
            candidate_starts_.insert(candidate_starts_.begin(), starts.begin(), starts.end());
            candidate_tone_relaxed_.insert(candidate_tone_relaxed_.begin(), phrases.size(), false);
        }

        if (!candidates_.empty()) {
            rank_candidates_in_context();
        }

        candidate_column_headers_.clear();
        bool grouped_columns = false;

        // For external fuzzy touch keyboards (where a tone tap may drift e.g. 4->3 or 6->4),
        // organize the candidate table into clear columns grouped by exact Zhuyin reading/tone
        // (e.g. [ㄕˋ] | [ㄕˊ] | [ㄕ] | [ㄕˇ], plus optional [異調詞] for 2-syllable tone-drift
        // phrases) so the user immediately knows which column to scan and pick with ▶/◀ + 1-9!
        if (external_fuzzy_mode_ && candidate_target_idx_ < committed_syllables_.size()
            && literal_texts_[candidate_target_idx_].empty()) {
            constexpr Tone kAllTones[] = {Tone::Tone1, Tone::Tone2, Tone::Tone3, Tone::Tone4, Tone::Tone5};
            auto already_present = [&](const std::string& text, size_t start, size_t len) {
                for (size_t i = 0; i < candidates_.size(); ++i) {
                    if (candidates_[i].text == text && candidate_starts_[i] == start
                        && candidates_[i].syllable_length == len) {
                        return true;
                    }
                }
                return false;
            };

            struct ToneCol {
                std::string header;
                double sort_score = -1e9;
                std::vector<WordCandidate> items;
                std::vector<size_t> starts;
                std::vector<bool> relaxed;
            };

            Syllable target_syl = committed_syllables_[candidate_target_idx_];

            // Column 0: exact reading typed by user (phrases + single chars in ranked order)
            ToneCol col0;
            col0.header = target_syl.to_string();
            col0.items = candidates_;
            col0.starts = candidate_starts_;
            col0.relaxed.assign(candidates_.size(), false);

            // Optional Column: 2-syllable tone-relaxed phrases (e.g. ㄉㄠˇ ㄌㄧˇ -> 道理)
            std::vector<std::pair<WordCandidate, size_t>> alt_phrases;
            auto collect_alt_2gram = [&](size_t s0) {
                if (s0 + 1 >= committed_syllables_.size()) return;
                if (!literal_texts_[s0].empty() || !literal_texts_[s0 + 1].empty()) return;
                Syllable base0 = committed_syllables_[s0];
                Syllable base1 = committed_syllables_[s0 + 1];
                for (int vary = 0; vary < 2; ++vary) {
                    for (Tone t : kAllTones) {
                        Syllable a = base0, b = base1;
                        if (vary == 0) { if (t == base0.tone) continue; a.tone = t; }
                        else           { if (t == base1.tone) continue; b.tone = t; }
                        auto found = trie_.lookup_exact({a, b});
                        for (size_t k = 0; k < std::min<size_t>(2, found.size()); ++k) {
                            if (!already_present(found[k].text, s0, 2)) {
                                alt_phrases.emplace_back(found[k], s0);
                            }
                        }
                    }
                }
            };
            if (candidate_target_idx_ > 0) collect_alt_2gram(candidate_target_idx_ - 1);
            if (candidate_target_idx_ + 1 < committed_syllables_.size()) collect_alt_2gram(candidate_target_idx_);
            std::sort(alt_phrases.begin(), alt_phrases.end(),
                [](const auto& x, const auto& y) { return x.first < y.first; });
            ToneCol phrase_col;
            phrase_col.header = "異調詞";
            for (const auto& [cand, st] : alt_phrases) {
                if (phrase_col.items.size() >= 9) break;
                bool dup = already_present(cand.text, st, cand.syllable_length);
                for (size_t k = 0; k < phrase_col.items.size(); ++k) {
                    if (phrase_col.items[k].text == cand.text && phrase_col.starts[k] == st) {
                        dup = true;
                        break;
                    }
                }
                if (!dup) {
                    phrase_col.items.push_back(cand);
                    phrase_col.starts.push_back(st);
                    phrase_col.relaxed.push_back(true);
                }
            }

            // Alternate-tone single-character columns: 1 column per distinct Zhuyin tone!
            std::vector<ToneCol> alt_cols;
            for (Tone t : kAllTones) {
                if (t == target_syl.tone) continue;
                Syllable alt = target_syl;
                alt.tone = t;
                auto found = trie_.lookup_exact({alt});
                if (found.empty()) continue;
                ToneCol tc;
                tc.header = alt.to_string();
                tc.sort_score = found[0].log_prob;
                for (size_t k = 0; k < std::min<size_t>(18, found.size()); ++k) {
                    bool dup = false;
                    for (const auto& prev : tc.items) {
                        if (prev.text == found[k].text) { dup = true; break; }
                    }
                    if (!dup) {
                        tc.items.push_back(found[k]);
                        tc.starts.push_back(candidate_target_idx_);
                        tc.relaxed.push_back(true);
                    }
                }
                if (!tc.items.empty()) {
                    alt_cols.push_back(std::move(tc));
                }
            }
            std::sort(alt_cols.begin(), alt_cols.end(),
                [](const ToneCol& a, const ToneCol& b) { return a.sort_score > b.sort_score; });

            std::vector<ToneCol> cols;
            if (!col0.items.empty()) cols.push_back(std::move(col0));
            if (!phrase_col.items.empty() && cols.size() < 4) cols.push_back(std::move(phrase_col));
            for (auto& tc : alt_cols) {
                if (cols.size() >= 4) break;
                cols.push_back(std::move(tc));
            }

            if (cols.size() > 1) {
                grouped_columns = true;
                size_t max_items = 0;
                for (const auto& c : cols) max_items = std::max(max_items, c.items.size());
                const size_t num_pages = std::min<size_t>(4, std::max<size_t>(1, (max_items + 8) / 9));
                const size_t stride_cols = (num_pages > 1) ? 4 : cols.size();

                candidates_.clear();
                candidate_starts_.clear();
                candidate_tone_relaxed_.clear();
                candidate_column_headers_.clear();

                for (size_t p = 0; p < num_pages; ++p) {
                    for (size_t c = 0; c < stride_cols; ++c) {
                        const bool has_col = (c < cols.size());
                        const bool has_page_items = has_col && (p * 9 < cols[c].items.size());
                        candidate_column_headers_.push_back(has_page_items ? cols[c].header : std::string{});
                        for (size_t r = 0; r < 9; ++r) {
                            const size_t idx = p * 9 + r;
                            if (has_col && idx < cols[c].items.size()) {
                                candidates_.push_back(cols[c].items[idx]);
                                candidate_starts_.push_back(cols[c].starts[idx]);
                                candidate_tone_relaxed_.push_back(cols[c].relaxed[idx]);
                            } else {
                                WordCandidate empty_slot;
                                empty_slot.syllable_length = 0;
                                candidates_.push_back(empty_slot);
                                candidate_starts_.push_back(candidate_target_idx_);
                                candidate_tone_relaxed_.push_back(false);
                            }
                        }
                    }
                }
            }
        }

        if (!candidates_.empty()) {
            candidate_page_ = 0;
            selected_in_page_ = 0;
            while (selected_in_page_ < candidates_.size() && candidates_[selected_in_page_].text.empty()) {
                ++selected_in_page_;
            }
            if (selected_in_page_ >= candidates_.size()) selected_in_page_ = 0;
            is_expanded_ = grouped_columns;
            state_ = EngineState::CandidateOpen;
        }
    }

    WordReading candidate_word_at(size_t index) const {
        if (index >= candidates_.size() || candidates_[index].text.empty() || candidates_[index].syllable_length == 0) {
            return WordReading{};
        }
        return {candidates_[index].text,
            reading_for(committed_syllables_, candidate_starts_[index], candidates_[index].syllable_length)};
    }

    void rank_candidates_in_context() {
        // Each group replaces the same reading. Score it against the current
        // words just outside that span, leaving span order and fixed ranks intact.
        for (size_t first = 0; first < candidates_.size();) {
            const size_t start = candidate_starts_[first];
            const size_t length = candidates_[first].syllable_length;
            size_t last = first + 1;
            while (last < candidates_.size() && candidate_starts_[last] == start &&
                candidates_[last].syllable_length == length) {
                ++last;
            }
            std::string_view previous;
            std::string_view next;
            for (const auto& word : last_viterbi_.words) {
                if (word.start_syllable_idx + word.length == start) previous = word.text;
                if (word.start_syllable_idx == start + length) next = word.text;
            }
            if (last - first > 1 && (!previous.empty() || !next.empty())) {
                auto score = [&](const WordCandidate& word) {
                    return decoder_.score_candidate_in_context(previous, word.text, next, word.log_prob);
                };
                std::stable_sort(candidates_.begin() + first, candidates_.begin() + last,
                    [&](const WordCandidate& a, const WordCandidate& b) {
                        if (a.manual_rank >= 0 || b.manual_rank >= 0) return a < b;
                        return score(a) > score(b);
                    });
            }
            first = last;
        }
    }

    bool select_candidate_in_current_page(size_t index_in_page) {
        size_t per_page = candidates_per_page();
        size_t global_idx = candidate_page_ * per_page + index_in_page;
        if (global_idx >= candidates_.size()) return false;

        const auto chosen = candidates_[global_idx];
        if (chosen.text.empty() || chosen.syllable_length == 0) return false;

        // 決定此候選詞實際起始音節位置
        size_t pin_start = candidate_starts_[global_idx];
        if (pin_start + chosen.syllable_length > committed_syllables_.size()) return false;

        // 若為標點符號/文字 literal，直接替換 literal 內容並更新
        if (!literal_texts_[pin_start].empty()) {
            literal_texts_[pin_start] = chosen.text;
            update_viterbi();
            candidates_.clear();
            candidate_starts_.clear();
            cursor_idx_ = std::min(committed_syllables_.size(), pin_start + 1);
            state_ = EngineState::Composing;
            return true;
        }

        // 1. 觸發個人詞頻學習與跨裝置增量日誌寫入（聲調寬鬆候選不寫入舊讀音學習，避免污染詞頻）
        const bool tone_relaxed = global_idx < candidate_tone_relaxed_.size() && candidate_tone_relaxed_[global_idx];
        std::vector<Syllable> sub_syllables(
            committed_syllables_.begin() + static_cast<std::ptrdiff_t>(pin_start),
            committed_syllables_.begin() + static_cast<std::ptrdiff_t>(pin_start + chosen.syllable_length)
        );
        // Private additions stay in the private overlay. Recording them in the
        // legacy journal would resurrect deleted words and leak local vocabulary.
        if (!tone_relaxed && !trie_.is_private_word(sub_syllables, chosen.text)) {
            if (journal_) journal_->record_learning(trie_, sub_syllables, chosen.text, 1);
            else trie_.apply_user_delta(sub_syllables, chosen.text, 1);
        }

        // 2. 移除與新鎖定區間重疊的舊鎖定，並加入新的 PinnedSegment
        size_t pin_end = pin_start + chosen.syllable_length;
        pins_.erase(
            std::remove_if(pins_.begin(), pins_.end(), [&](const PinnedSegment& p) {
                size_t p_end = p.start_syllable_idx + p.length;
                return (pin_start < p_end && pin_end > p.start_syllable_idx);
            }),
            pins_.end()
        );
        pins_.push_back(PinnedSegment{pin_start, chosen.syllable_length, chosen.text});

        // 3. 重新計算整句 Viterbi
        update_viterbi();
        candidates_.clear();
        candidate_starts_.clear();
        candidate_tone_relaxed_.clear();
        candidate_column_headers_.clear();

        // Choosing only pins the word; keep the composition editable for reselection.
        // Enter in Composing is the separate, explicit document commit.
        is_expanded_ = false;
        cursor_idx_ = std::min(committed_syllables_.size(), pin_end);
        state_ = EngineState::Composing;
        return true;
    }

    void commit_current_composition(std::string& out_commit_text) {
        if (!current_syllable_.is_empty()) {
            if (current_syllable_.tone == Tone::None) current_syllable_.tone = Tone::Tone1;
            insert_completed_syllable(current_syllable_);
            current_syllable_ = Syllable{};
            component_order_.clear();
            update_viterbi();
        }
        out_commit_text = (charset_ == OutputCharset::Simplified)
            ? HanziConverter::to_simplified(preview_text_)
            : preview_text_;
        reset();
    }

    void handle_backspace() {
        if (!current_syllable_.is_empty()) {
            if (!component_order_.empty()) {
                auto cat = component_order_.back();
                component_order_.pop_back();
                if (cat == ZhuyinParser::KeyMapping::Category::Rhyme) current_syllable_.rhyme.clear();
                else if (cat == ZhuyinParser::KeyMapping::Category::Medial) current_syllable_.medial.clear();
                else if (cat == ZhuyinParser::KeyMapping::Category::Consonant) current_syllable_.consonant.clear();
            } else {
                if (!current_syllable_.rhyme.empty()) current_syllable_.rhyme.clear();
                else if (!current_syllable_.medial.empty()) current_syllable_.medial.clear();
                else if (!current_syllable_.consonant.empty()) current_syllable_.consonant.clear();
            }
        } else if (cursor_idx_ > 0 && !committed_syllables_.empty()) {
            size_t del_idx = cursor_idx_ - 1;
            // 移除涵蓋 del_idx 的任何鎖定，並將後方的鎖定索引減 1
            pins_.erase(
                std::remove_if(pins_.begin(), pins_.end(), [&](const PinnedSegment& p) {
                    return del_idx >= p.start_syllable_idx && del_idx < p.start_syllable_idx + p.length;
                }),
                pins_.end()
            );
            for (auto& p : pins_) {
                if (p.start_syllable_idx > del_idx) p.start_syllable_idx--;
            }
            committed_syllables_.erase(committed_syllables_.begin() + static_cast<std::ptrdiff_t>(del_idx));
            literal_texts_.erase(literal_texts_.begin() + static_cast<std::ptrdiff_t>(del_idx));
            cursor_idx_--;
            update_viterbi();
        }

        if (committed_syllables_.empty() && current_syllable_.is_empty()) {
            reset();
        } else {
            state_ = EngineState::Composing;
        }
    }

    void handle_delete() {
        if (cursor_idx_ < committed_syllables_.size()) {
            size_t del_idx = cursor_idx_;
            pins_.erase(
                std::remove_if(pins_.begin(), pins_.end(), [&](const PinnedSegment& p) {
                    return del_idx >= p.start_syllable_idx && del_idx < p.start_syllable_idx + p.length;
                }),
                pins_.end()
            );
            for (auto& p : pins_) {
                if (p.start_syllable_idx > del_idx) p.start_syllable_idx--;
            }
            committed_syllables_.erase(committed_syllables_.begin() + static_cast<std::ptrdiff_t>(del_idx));
            literal_texts_.erase(literal_texts_.begin() + static_cast<std::ptrdiff_t>(del_idx));
            update_viterbi();
        }
        if (committed_syllables_.empty() && current_syllable_.is_empty()) {
            reset();
        }
    }
};

} // namespace eime
