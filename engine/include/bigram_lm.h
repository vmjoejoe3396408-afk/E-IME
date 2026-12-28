#pragma once

#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace eime {

// 緊湊型 CSR 統計 Bigram 語言模型（支援二進位快取 EMBIGR01 與零配置查詢）
class BigramLM {
public:
    static constexpr char kBinaryMagic[8] = {'E', 'M', 'B', 'I', 'G', 'R', '0', '1'};

    struct Edge {
        uint32_t curr_id = 0;
        float prob = 0.0f;
    };

    struct TransparentStringHash {
        using is_transparent = void;
        size_t operator()(std::string_view sv) const noexcept {
            return std::hash<std::string_view>{}(sv);
        }
        size_t operator()(const std::string& s) const noexcept {
            return std::hash<std::string_view>{}(s);
        }
    };

    struct TransparentStringEqual {
        using is_transparent = void;
        bool operator()(std::string_view a, std::string_view b) const noexcept {
            return a == b;
        }
    };

    void clear() {
        vocab_.clear();
        word_to_id_.clear();
        offsets_.clear();
        edges_.clear();
        bos_id_ = 0;
    }

    bool empty() const {
        return edges_.empty();
    }

    size_t vocab_size() const {
        return vocab_.size();
    }

    size_t bigram_count() const {
        return edges_.size();
    }

    uint32_t bos_id() const {
        return bos_id_;
    }

    uint32_t word_id(std::string_view word) const {
        if (word_to_id_.empty()) return 0;
        auto it = word_to_id_.find(word);
        return it == word_to_id_.end() ? 0 : it->second;
    }

    bool has_outgoing(uint32_t prev_id) const {
        return prev_id > 0 && static_cast<size_t>(prev_id) + 1 < offsets_.size() &&
               offsets_[prev_id] < offsets_[prev_id + 1];
    }

    float lookup_prob(uint32_t prev_id, uint32_t curr_id) const {
        if (prev_id == 0 || curr_id == 0 || static_cast<size_t>(prev_id) + 1 >= offsets_.size()) {
            return 0.0f;
        }
        const uint32_t begin = offsets_[prev_id];
        const uint32_t end = offsets_[prev_id + 1];
        if (begin >= end) return 0.0f;

        auto first = edges_.begin() + begin;
        auto last = edges_.begin() + end;
        auto it = std::lower_bound(first, last, curr_id, [](const Edge& e, uint32_t target) {
            return e.curr_id < target;
        });
        if (it != last && it->curr_id == curr_id) {
            return it->prob;
        }
        return 0.0f;
    }

    float lookup_prob(std::string_view prev, std::string_view curr) const {
        if (edges_.empty()) return 0.0f;
        const uint32_t pid = word_id(prev);
        if (pid == 0) return 0.0f;
        const uint32_t cid = word_id(curr);
        if (cid == 0) return 0.0f;
        return lookup_prob(pid, cid);
    }

    // 供單元測試與工具以記憶體資料直接建構 Bigram 模型
    void build_from_entries(const std::vector<std::tuple<std::string, std::string, float>>& raw_entries) {
        clear();
        if (raw_entries.empty()) return;

        // ID 0 保留給未登錄詞
        vocab_.push_back("");
        auto intern = [&](const std::string& w) -> uint32_t {
            auto it = word_to_id_.find(w);
            if (it != word_to_id_.end()) return it->second;
            uint32_t id = static_cast<uint32_t>(vocab_.size());
            vocab_.push_back(w);
            word_to_id_.emplace(w, id);
            return id;
        };

        std::vector<std::tuple<uint32_t, uint32_t, float>> pairs;
        pairs.reserve(raw_entries.size());
        for (const auto& [prev, curr, prob] : raw_entries) {
            if (prev.empty() || curr.empty() || prob <= 0.0f) continue;
            uint32_t pid = intern(prev);
            uint32_t cid = intern(curr);
            pairs.emplace_back(pid, cid, prob);
        }

        bos_id_ = word_id("<s>");

        std::sort(pairs.begin(), pairs.end(), [](const auto& a, const auto& b) {
            if (std::get<0>(a) != std::get<0>(b)) return std::get<0>(a) < std::get<0>(b);
            if (std::get<1>(a) != std::get<1>(b)) return std::get<1>(a) < std::get<1>(b);
            return std::get<2>(a) > std::get<2>(b);
        });

        // 依 CSR 結構壓縮（同 (pid, cid) 保留最高機率）
        offsets_.assign(vocab_.size() + 1, 0);
        edges_.reserve(pairs.size());
        uint32_t last_p = 0;
        uint32_t last_c = 0;
        bool has_last = false;
        for (const auto& [pid, cid, prob] : pairs) {
            if (has_last && pid == last_p && cid == last_c) continue;
            edges_.push_back({cid, prob});
            offsets_[pid + 1]++;
            last_p = pid;
            last_c = cid;
            has_last = true;
        }
        for (size_t i = 1; i < offsets_.size(); ++i) {
            offsets_[i] += offsets_[i - 1];
        }
    }

    bool save_to_binary(const std::filesystem::path& bin_path) const {
        try {
            std::ofstream out(bin_path, std::ios::binary | std::ios::trunc);
            if (!out.is_open()) return false;

            out.write(kBinaryMagic, 8);
            const uint32_t v_count = static_cast<uint32_t>(vocab_.size());
            const uint32_t e_count = static_cast<uint32_t>(edges_.size());
            out.write(reinterpret_cast<const char*>(&v_count), sizeof(v_count));
            out.write(reinterpret_cast<const char*>(&e_count), sizeof(e_count));
            out.write(reinterpret_cast<const char*>(&bos_id_), sizeof(bos_id_));

            for (const auto& w : vocab_) {
                uint16_t len = static_cast<uint16_t>(std::min<size_t>(w.size(), 65535));
                out.write(reinterpret_cast<const char*>(&len), sizeof(len));
                if (len > 0) out.write(w.data(), len);
            }
            if (!offsets_.empty()) {
                out.write(reinterpret_cast<const char*>(offsets_.data()),
                          static_cast<std::streamsize>(offsets_.size() * sizeof(uint32_t)));
            }
            if (!edges_.empty()) {
                out.write(reinterpret_cast<const char*>(edges_.data()),
                          static_cast<std::streamsize>(edges_.size() * sizeof(Edge)));
            }
            return out.good();
        } catch (...) {
            return false;
        }
    }

    bool load_from_binary(const std::filesystem::path& bin_path, bool verbose = true) {
        try {
            std::ifstream in(bin_path, std::ios::binary);
            if (!in.is_open()) return false;

            char magic[8] = {0};
            in.read(magic, 8);
            if (std::memcmp(magic, kBinaryMagic, 8) != 0) return false;

            uint32_t v_count = 0;
            uint32_t e_count = 0;
            uint32_t bos = 0;
            in.read(reinterpret_cast<char*>(&v_count), sizeof(v_count));
            in.read(reinterpret_cast<char*>(&e_count), sizeof(e_count));
            in.read(reinterpret_cast<char*>(&bos), sizeof(bos));
            if (!in.good() || v_count == 0) return false;

            std::vector<std::string> next_vocab(v_count);
            std::unordered_map<std::string, uint32_t, TransparentStringHash, TransparentStringEqual> next_map;
            next_map.reserve(v_count);
            for (uint32_t i = 0; i < v_count; ++i) {
                uint16_t len = 0;
                in.read(reinterpret_cast<char*>(&len), sizeof(len));
                next_vocab[i].resize(len);
                if (len > 0) in.read(&next_vocab[i][0], len);
                if (i > 0) next_map.emplace(next_vocab[i], i);
            }

            std::vector<uint32_t> next_offsets(static_cast<size_t>(v_count) + 1);
            in.read(reinterpret_cast<char*>(next_offsets.data()),
                    static_cast<std::streamsize>(next_offsets.size() * sizeof(uint32_t)));

            std::vector<Edge> next_edges(e_count);
            if (e_count > 0) {
                in.read(reinterpret_cast<char*>(next_edges.data()),
                        static_cast<std::streamsize>(next_edges.size() * sizeof(Edge)));
            }
            if (!in.good()) return false;

            vocab_ = std::move(next_vocab);
            word_to_id_ = std::move(next_map);
            offsets_ = std::move(next_offsets);
            edges_ = std::move(next_edges);
            bos_id_ = bos;

            if (verbose) {
                std::cout << "[eime::BigramLM] 自二進位快取載入 " << edges_.size()
                          << " 條 Bigram (" << bin_path << ")" << std::endl;
            }
            return true;
        } catch (...) {
            return false;
        }
    }

    bool load_from_file(const std::filesystem::path& filepath, bool verbose = true) {
        namespace fs = std::filesystem;
        std::error_code ec;

        fs::path bin_path = filepath;
        bin_path += ".bin";
        if (fs::exists(bin_path, ec) && fs::exists(filepath, ec)) {
            auto bin_time = fs::last_write_time(bin_path, ec);
            auto txt_time = fs::last_write_time(filepath, ec);
            if (!ec && bin_time >= txt_time) {
                if (load_from_binary(bin_path, verbose)) {
                    return true;
                }
            }
        }

        std::ifstream file(filepath, std::ios::binary);
        if (!file.is_open()) {
            return false;
        }

        clear();
        vocab_.reserve(50000);
        word_to_id_.reserve(65536);
        vocab_.push_back("");

        auto intern = [&](std::string_view w) -> uint32_t {
            auto it = word_to_id_.find(w);
            if (it != word_to_id_.end()) return it->second;
            uint32_t id = static_cast<uint32_t>(vocab_.size());
            vocab_.emplace_back(w);
            word_to_id_.emplace(vocab_.back(), id);
            return id;
        };

        struct PairEdge {
            uint32_t pid;
            uint32_t cid;
            float prob;
        };
        std::vector<PairEdge> pairs;
        pairs.reserve(210000);

        std::string line;
        while (std::getline(file, line)) {
            if (line.empty() || line[0] == '#') continue;
            while (!line.empty() && (line.back() == '\r' || line.back() == '\n')) {
                line.pop_back();
            }
            const size_t t1 = line.find('\t');
            if (t1 == std::string::npos || t1 == 0) continue;
            const size_t t2 = line.find('\t', t1 + 1);
            if (t2 == std::string::npos || t2 == t1 + 1) continue;

            char* endptr = nullptr;
            const float prob = std::strtof(line.c_str() + t2 + 1, &endptr);
            if (endptr == line.c_str() + t2 + 1 || prob <= 0.0f) continue;

            const uint32_t pid = intern(std::string_view(line.data(), t1));
            const uint32_t cid = intern(std::string_view(line.data() + t1 + 1, t2 - t1 - 1));
            pairs.push_back({pid, cid, prob});
        }

        if (pairs.empty()) return false;
        bos_id_ = word_id("<s>");

        std::sort(pairs.begin(), pairs.end(), [](const PairEdge& a, const PairEdge& b) {
            if (a.pid != b.pid) return a.pid < b.pid;
            if (a.cid != b.cid) return a.cid < b.cid;
            return a.prob > b.prob;
        });

        offsets_.assign(vocab_.size() + 1, 0);
        edges_.reserve(pairs.size());
        uint32_t last_p = 0;
        uint32_t last_c = 0;
        bool has_last = false;
        for (const auto& p : pairs) {
            if (has_last && p.pid == last_p && p.cid == last_c) continue;
            edges_.push_back({p.cid, p.prob});
            offsets_[p.pid + 1]++;
            last_p = p.pid;
            last_c = p.cid;
            has_last = true;
        }
        for (size_t i = 1; i < offsets_.size(); ++i) {
            offsets_[i] += offsets_[i - 1];
        }

        if (!empty()) {
            save_to_binary(bin_path);
            if (verbose) {
                std::cout << "[eime::BigramLM] 載入 " << edges_.size()
                          << " 條統計 Bigram (" << filepath << ")" << std::endl;
            }
            return true;
        }
        return false;
    }

private:
    std::vector<std::string> vocab_;
    std::unordered_map<std::string, uint32_t, TransparentStringHash, TransparentStringEqual> word_to_id_;
    std::vector<uint32_t> offsets_;
    std::vector<Edge> edges_;
    uint32_t bos_id_ = 0;
};

} // namespace eime
