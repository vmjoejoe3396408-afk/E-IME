#pragma once

#include <windows.h>
#include <cstdint>
#include <cstring>
#include <string_view>

namespace eime {

// Universal external composition bridge protocol (v1).
// Allows any external soft keyboard, fuzzy touch decoder, voice, or remote input host
// to drive E-IME's native Windows TSF inline composition, Viterbi decoding, personal
// vocabulary, and cursor-following candidate window via WM_COPYDATA.
inline constexpr wchar_t EXT_BRIDGE_WND_CLASS[] = L"EIME_ExternalBridge_v1";
inline constexpr uint32_t EXT_BRIDGE_MAGIC      = 0x45494D45u; // 'EIME'
inline constexpr uint16_t EXT_BRIDGE_VERSION    = 1u;
inline constexpr uint32_t EXT_BRIDGE_MAX_BYTES  = 65536u;

enum class ExternalBridgeAction : uint8_t {
    SetZhuyin     = 1, // str1 = space-separated completed Zhuyin syllables, str2 = pending partial Zhuyin
    SetText       = 2, // str1 = raw UTF-8 inline preview text (e.g. fuzzy English / dictation)
    Commit        = 3, // str1 empty -> commit current E-IME composition; str1 non-empty -> commit override text
    Cancel        = 4, // cancel active composition and clear inline underline
    Ping          = 5, // probe whether this E-IME instance has an active TSF focus context
    Seal          = 6, // seal active external span into E-IME buffer without committing (for arrows/candidates/paste/mode switch)
    InsertLiteral = 7, // seal active external span and insert UTF-8 literal text at cursor inside composition
    QueryState    = 8, // returns 1=Idle, 2=Composing, 3=CandidateOpen (0=inactive/unsupported)
};

#pragma pack(push, 1)
struct ExternalBridgePacketHeader {
    uint32_t magic;
    uint16_t version;
    uint8_t  action;
    uint8_t  flags;
    uint32_t len1;
    uint32_t len2;
};
#pragma pack(pop)

static_assert(sizeof(ExternalBridgePacketHeader) == 16, "ExternalBridgePacketHeader must be 16 bytes");

struct ExternalBridgeMessage {
    ExternalBridgeAction action = ExternalBridgeAction::Ping;
    uint8_t flags = 0;
    std::string_view str1;
    std::string_view str2;
};

inline bool parse_external_bridge_packet(const COPYDATASTRUCT* cds, ExternalBridgeMessage& out) {
    if (!cds || cds->dwData != EXT_BRIDGE_MAGIC || !cds->lpData) return false;
    if (cds->cbData < sizeof(ExternalBridgePacketHeader) || cds->cbData > EXT_BRIDGE_MAX_BYTES) return false;

    ExternalBridgePacketHeader hdr{};
    std::memcpy(&hdr, cds->lpData, sizeof(hdr));
    if (hdr.magic != EXT_BRIDGE_MAGIC || hdr.version != EXT_BRIDGE_VERSION) return false;
    if (hdr.action < static_cast<uint8_t>(ExternalBridgeAction::SetZhuyin) ||
        hdr.action > static_cast<uint8_t>(ExternalBridgeAction::QueryState)) {
        return false;
    }
    const uint64_t expected = static_cast<uint64_t>(sizeof(hdr)) + hdr.len1 + hdr.len2;
    if (expected != cds->cbData) return false;

    const char* payload = reinterpret_cast<const char*>(cds->lpData) + sizeof(hdr);
    out.action = static_cast<ExternalBridgeAction>(hdr.action);
    out.flags = hdr.flags;
    out.str1 = std::string_view(payload, hdr.len1);
    out.str2 = std::string_view(payload + hdr.len1, hdr.len2);
    return true;
}

} // namespace eime
