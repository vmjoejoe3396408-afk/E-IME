#pragma once

#include "trie.h"
#include <vector>
#include <string>
#include <string_view>
#include <unordered_map>
#include <limits>
#include <algorithm>

namespace eime {

// 使用者在組字區內透過游標手動選字鎖定的區段 (MS-IME 核心行為)
struct PinnedSegment {
    size_t start_syllable_idx = 0;
    size_t length = 1;
    std::string text;
};

struct SegmentedWord {
    std::string text;
    size_t start_syllable_idx = 0;
    size_t length = 1; // 涵蓋的音節數
    double score = 0.0;
    bool is_pinned = false;
};

struct ViterbiResult {
    std::string full_sentence;
    std::vector<SegmentedWord> words;
    // 每個音節位置對應到的輸出字詞片段 (方便組字區游標精準定位顯示)
    std::vector<std::string> per_syllable_chars;
    double total_score = -1e9;
};

struct ViterbiConfig {
    double length_bonus = 2.2;
    double rewrite_cost = 1.25;
};

class ViterbiDecoder {
public:
    explicit ViterbiDecoder(const ZhuyinTrie& trie, ViterbiConfig config = {})
        : trie_(trie), config_(config) {}

    ViterbiResult decode(
        const std::vector<Syllable>& syllables,
        const std::vector<PinnedSegment>& pins = {},
        const std::vector<SegmentedWord>& previous_words = {}
    ) const {
        if (syllables.empty()) return {};

        const size_t count = syllables.size();
        const auto& rules = transition_rules();
        struct Path {
            double score = 0.0;
            const std::vector<TransitionRule>* context = nullptr;
            size_t modified_prev_id = 0;
            SegmentedWord word;
            size_t previous_path = 0;
        };
        // Prefixes with the same outgoing rules and straddling previous-word
        // rewrite state are interchangeable for the rest of the sentence.
        std::vector<std::vector<Path>> paths(count + 1);
        paths.front().emplace_back();

        std::vector<size_t> previous_word_id(count, 0);
        std::vector<std::string> previous_chars(count);
        size_t next_prev_id = 0;
        for (const auto& word : previous_words) {
            if (word.is_pinned || word.length < 2 || word.start_syllable_idx >= count ||
                word.length > count - word.start_syllable_idx) continue;
            auto chars = split_utf8_chars(word.text);
            if (chars.size() == word.length) {
                ++next_prev_id;
                for (size_t i = 0; i < word.length; ++i) {
                    previous_word_id[word.start_syllable_idx + i] = next_prev_id;
                    previous_chars[word.start_syllable_idx + i] = std::move(chars[i]);
                }
            }
        }

        std::vector<const PinnedSegment*> pin_starts(count, nullptr);
        for (const auto& pin : pins) {
            if (pin.start_syllable_idx < count && pin.length > 0 &&
                pin.length <= count - pin.start_syllable_idx && !pin_starts[pin.start_syllable_idx]) {
                pin_starts[pin.start_syllable_idx] = &pin;
            }
        }
        size_t next_pin = 0;
        for (size_t start = 0; start < count; ++start) {
            if (paths[start].empty()) continue;

            auto extend = [&](const std::string& text, size_t length, double word_score, double base_edge_score,
                              bool pinned, const std::vector<size_t>& edge_mod_ids) {
                const size_t end = start + length;
                const size_t straddle_end = (end < count && previous_word_id[end - 1] != 0 &&
                    previous_word_id[end - 1] == previous_word_id[end]) ? previous_word_id[end - 1] : 0;
                const bool edge_mods_straddle = straddle_end != 0 &&
                    std::find(edge_mod_ids.begin(), edge_mod_ids.end(), straddle_end) != edge_mod_ids.end();

                const auto& prefixes = paths[start];
                auto& endings = paths[end];
                const auto rule = rules.find(text);
                const auto* context = rule == rules.end() ? nullptr : &rule->second;

                // Evaluate per outgoing modified_prev_id state (at most 2: 0 or straddle_end).
                for (size_t state_idx = 0; state_idx < (straddle_end != 0 ? 2u : 1u); ++state_idx) {
                    const size_t target_mod = state_idx == 0 ? 0 : straddle_end;
                    size_t best_prefix = 0;
                    double best_score = -std::numeric_limits<double>::infinity();
                    bool found_prefix = false;
                    for (size_t i = 0; i < prefixes.size(); ++i) {
                        const size_t pref_mod = prefixes[i].modified_prev_id;
                        const size_t next_mod = (straddle_end != 0 && (pref_mod == straddle_end || edge_mods_straddle))
                            ? straddle_end : 0;
                        if (next_mod != target_mod) continue;

                        const bool already_paid = pref_mod != 0 &&
                            std::find(edge_mod_ids.begin(), edge_mod_ids.end(), pref_mod) != edge_mod_ids.end();
                        const size_t new_breaks = edge_mod_ids.size() - (already_paid ? 1u : 0u);
                        const double rewrite_cost = config_.rewrite_cost * static_cast<double>(new_breaks);
                        const double score = prefixes[i].score + base_edge_score - rewrite_cost +
                            score_transition(prefixes[i].context, text);
                        if (!found_prefix || score > best_score) {
                            found_prefix = true;
                            best_prefix = i;
                            best_score = score;
                        }
                    }
                    if (!found_prefix) continue;

                    auto ending = std::find_if(endings.begin(), endings.end(), [context, target_mod](const Path& path) {
                        return path.context == context && path.modified_prev_id == target_mod;
                    });
                    if (ending == endings.end()) {
                        endings.push_back({best_score, context, target_mod, {text, start, length, word_score, pinned}, best_prefix});
                    } else if (best_score > ending->score) {
                        *ending = {best_score, context, target_mod, {text, start, length, word_score, pinned}, best_prefix};
                    }
                }
            };

            static const std::vector<size_t> kNoMods;
            if (const auto* pin = pin_starts[start]) {
                extend(pin->text, pin->length, 0.0, 50.0, true, kNoMods);
                continue;
            }
            next_pin = std::max(next_pin, start + 1);
            while (next_pin < count && !pin_starts[next_pin]) ++next_pin;

            bool matched = false;
            std::vector<size_t> edge_mod_ids;
            for (const auto& word : trie_.lookup_prefixes(syllables, start)) {
                const size_t end = start + word.syllable_length;
                if (end > next_pin) continue;
                matched = true;

                // Charge 1.25 at most once per previous multi-syllable word whose
                // characters are actually changed, never per overwritten character
                // and never when a word boundary shifts without altering characters.
                edge_mod_ids.clear();
                if (std::any_of(previous_word_id.begin() + start, previous_word_id.begin() + end,
                    [](size_t pid) { return pid != 0; })) {
                    const auto chars = split_utf8_chars(word.text);
                    for (size_t i = start; i < end; ++i) {
                        const size_t pid = previous_word_id[i];
                        if (pid != 0 &&
                            (chars.size() != word.syllable_length || previous_chars[i] != chars[i - start])) {
                            if (edge_mod_ids.empty() || edge_mod_ids.back() != pid) {
                                edge_mod_ids.push_back(pid);
                            }
                        }
                    }
                }
                const double length_bonus = config_.length_bonus * static_cast<double>(word.syllable_length - 1);
                extend(word.text, word.syllable_length, word.log_prob, word.log_prob + length_bonus, false, edge_mod_ids);
            }

            if (!matched) extend(syllables[start].to_string(), 1, -25.0, -25.0, false, kNoMods);
        }

        if (paths.back().empty()) return {};
        const auto best = std::max_element(paths.back().begin(), paths.back().end(),
            [](const Path& a, const Path& b) { return a.score < b.score; });

        ViterbiResult result;
        result.total_score = best->score;
        size_t path_idx = static_cast<size_t>(best - paths.back().begin());
        for (size_t end = count; end > 0;) {
            const auto& path = paths[end][path_idx];
            result.words.push_back(path.word);
            end = path.word.start_syllable_idx;
            path_idx = path.previous_path;
        }
        std::reverse(result.words.begin(), result.words.end());
        result.per_syllable_chars.resize(count);
        for (const auto& word : result.words) {
            result.full_sentence += word.text;
            auto chars = split_utf8_chars(word.text);
            if (chars.size() == word.length) {
                std::move(chars.begin(), chars.end(), result.per_syllable_chars.begin() + word.start_syllable_idx);
            } else {
                result.per_syllable_chars[word.start_syllable_idx] = word.text;
            }
        }
        return result;
    }

    static double compute_transition_score(std::string_view previous, std::string_view current) {
        const auto& rules = transition_rules();
        const auto group = rules.find(previous);
        return score_transition(group == rules.end() ? nullptr : &group->second, current);
    }

    static std::vector<std::string> split_utf8_chars(std::string_view str) {
        std::vector<std::string> chars;
        size_t i = 0;
        while (i < str.size()) {
            size_t len = 1;
            unsigned char lead = static_cast<unsigned char>(str[i]);
            if ((lead & 0xF8) == 0xF0) len = 4;
            else if ((lead & 0xF0) == 0xE0) len = 3;
            else if ((lead & 0xC0) == 0xC0) len = 2;
            chars.emplace_back(str.substr(i, len));
            i += len;
        }
        return chars;
    }

private:
    struct TransitionRule {
        double score;
        std::vector<std::string_view> following;
    };

    static double score_transition(const std::vector<TransitionRule>* rules, std::string_view current) {
        if (rules) {
            for (const auto& rule : *rules) {
                if (std::find(rule.following.begin(), rule.following.end(), current) != rule.following.end()) {
                    return rule.score;
                }
            }
        }
        return 0.0;
    }

    static const std::unordered_map<std::string_view, std::vector<TransitionRule>>& transition_rules() {
        static const std::unordered_map<std::string_view, std::vector<TransitionRule>> rules = {
            {"這", {{-4.0, {"各項", "各項目"}}}},
            {"那", {{-4.0, {"各項", "各項目"}}}},
            // Penalize invalid "得" instead of granting a positive bonus to single-char "X → 的",
            // which otherwise splits multi-character words ending in X (e.g. 巨大的 → 各具+大+的).
            {"這樣", {{2.5, {"做"}}, {-6.0, {"得"}}}},
            {"那樣", {{2.5, {"做"}}, {-6.0, {"得"}}}},
            {"我", {{-4.5, {"得"}}}},
            {"你", {{-4.5, {"得"}}}},
            {"他", {{-4.5, {"得"}}}},
            {"她", {{-4.5, {"得"}}}},
            {"它", {{-4.5, {"得"}}}},
            {"是", {{-4.5, {"得"}}, {3.5, {"這樣"}}}},
            {"好", {{-4.5, {"得"}}}},
            {"大", {{-4.5, {"得"}}}},
            {"真", {{-4.5, {"得"}}}},
            {"最", {{-4.5, {"得"}}}},
            {"建議", {{-4.5, {"得"}}, {3.5, {"是"}}}},
            {"想法", {{-4.5, {"得"}}}},
            {"意思", {{-4.5, {"得"}}}},
            {"說", {{-4.5, {"得"}}}},
            {"覺", {{4.5, {"得"}}}},
            {"顯", {{4.5, {"得"}}}},
            {"變", {{4.5, {"得"}}}},
            {"長", {{4.5, {"得"}}}},
            {"獲", {{4.5, {"得"}}}},
            {"心", {{4.5, {"得"}}}},
            {"走", {{4.5, {"得"}}}},
            {"跑", {{4.5, {"得"}}}},
            {"做", {{4.5, {"得"}}, {4.0, {"好", "到", "完", "出", "事", "法", "夢", "錯"}}}},
            {"打", {{4.5, {"得"}}}},
            {"過", {{4.5, {"得"}}}},
            {"看", {{4.5, {"得"}}}},
            {"再", {{5.5, {"見", "說", "來", "次", "度", "試", "做", "想", "去", "給", "生", "開", "會", "加"}}}},
            {"在", {{-5.0, {"見", "次", "度"}},
                    {4.0, {"哪", "這", "那", "線", "家", "於", "場", "地", "國", "校"}}}},
            {"已", {{5.0, {"經", "成", "有", "達", "如", "無", "過", "定", "婚", "逝"}}}},
            {"以", {{4.5, {"為", "前", "後", "及", "便", "免", "往", "來", "致"}}, {-6.0, {"經"}}}},
            {"作", {{4.0, {"為", "品", "用", "風", "者", "戰", "業", "文", "家", "曲"}}}},
            {"因為", {{3.0, {"所以"}}}},
            {"如果", {{3.0, {"就"}}}},
            {"再做", {{3.0, {"一次", "幾次"}}}},
            {"再去", {{3.0, {"看看"}}}},
            {"先", {{2.0, {"等等", "等一下"}}}},
            {"喝", {{2.0, {"咖啡", "飲料", "果汁", "牛奶", "水", "茶"}}}},
            {"回到", {{2.0, {"家"}}}},
            {"才回到", {{2.0, {"家"}}}},
            {"有時候", {{2.0, {"會選"}}}},
        };
        return rules;
    }

    const ZhuyinTrie& trie_;
    ViterbiConfig config_;
};

} // namespace eime
