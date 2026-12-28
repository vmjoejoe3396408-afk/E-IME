#pragma once

#include <windows.h>
#include <msctf.h>
#include <string>
#include <memory>
#include <atomic>
#include <deque>
#include <optional>

#include "../engine/include/trie.h"
#include "../engine/include/viterbi.h"
#include "../engine/include/dict_loader.h"
#include "../engine/include/input_state_machine.h"
#include "../sync/include/sync_journal.h"
#include "../ui/candidate_window.h"
#include "display_attribute.h"
#include "diagnostics.h"
#include "external_bridge.h"
#include "../sync/include/user_preferences_store.h"

namespace eime {

extern HINSTANCE g_hInst;
extern std::atomic<long> g_dllRefCount;

struct EditSnapshot {
#ifdef EIME_ENABLE_DIAGNOSTICS
    std::uint64_t trace_id = 0, trace_key = 0;
#endif
    std::string committed;
    std::optional<size_t> commit_caret_offset;
    std::string preview;
    std::string display_with_cursor;
    size_t caret_offset = 0;
    size_t target_offset = 0;
    bool candidates_open = false;
    std::vector<WordCandidate> candidates;
    std::vector<std::string> column_headers;
    size_t selected = 0;
    size_t page = 0;
    size_t pages = 0;
    bool simplified = false;
    std::vector<WordReading> menu_candidates;
    size_t menu_page_start = 0;
    std::vector<WordReading> composition_words;
};

class EimeTextService : public ITfTextInputProcessor,
                        public ITfKeyEventSink,
                        public ITfCompositionSink,
                        public ITfDisplayAttributeProvider {
public:
    EimeTextService();
    virtual ~EimeTextService();

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppvObj) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;

    // ITfTextInputProcessor
    STDMETHODIMP Activate(ITfThreadMgr* ptim, TfClientId tid) override;
    STDMETHODIMP Deactivate() override;

    // ITfKeyEventSink
    STDMETHODIMP OnSetFocus(BOOL fForeground) override;
    STDMETHODIMP OnTestKeyDown(ITfContext* pic, WPARAM wParam, LPARAM lParam, BOOL* pfEaten) override;
    STDMETHODIMP OnTestKeyUp(ITfContext* pic, WPARAM wParam, LPARAM lParam, BOOL* pfEaten) override;
    STDMETHODIMP OnKeyDown(ITfContext* pic, WPARAM wParam, LPARAM lParam, BOOL* pfEaten) override;
    STDMETHODIMP OnKeyUp(ITfContext* pic, WPARAM wParam, LPARAM lParam, BOOL* pfEaten) override;
    STDMETHODIMP OnPreservedKey(ITfContext* pic, REFGUID rguid, BOOL* pfEaten) override;

    // ITfCompositionSink
    STDMETHODIMP OnCompositionTerminated(TfEditCookie ecWrite, ITfComposition* pComposition) override;

    // ITfDisplayAttributeProvider
    STDMETHODIMP EnumDisplayAttributeInfo(IEnumTfDisplayAttributeInfo **ppEnum) override;
    STDMETHODIMP GetDisplayAttributeInfo(REFGUID guid, ITfDisplayAttributeInfo **ppInfo) override;

    // 由 EditSession 回呼，執行實際的宿主組字緩衝區更新與游標追蹤
    void drain_edit_sessions(TfEditCookie ec, ITfContext* context, unsigned long generation);
    unsigned long activation_generation() const { return activation_generation_; }

    static char vk_to_daqian_char(WPARAM vk);

private:
#ifdef EIME_ENABLE_DIAGNOSTICS
    diag::Trace trace_;
#endif
    ULONG ref_count_;
    ITfThreadMgr* thread_mgr_;
    TfClientId client_id_;
    ITfComposition* composition_;

    TfGuidAtom atom_input_ = 0;
    TfGuidAtom atom_target_ = 0;

    ZhuyinTrie trie_;
    BigramLM bigram_lm_;
    std::unique_ptr<ViterbiDecoder> decoder_;
    std::unique_ptr<SyncJournal> journal_;
    std::unique_ptr<InputStateMachine> state_machine_;
    CandidateWindow candidate_window_;
    CandidateWindow mode_toast_;
    std::shared_ptr<UserPreferencesStore> user_preferences_;
    std::vector<WordReading> menu_candidates_;
    size_t menu_page_start_ = 0;
    std::vector<WordReading> menu_composition_;
    unsigned long menu_generation_ = 0;
    bool personal_ui_active_ = false;
    void reload_user_preferences(bool force = false);
    void handle_candidate_menu(size_t index, POINT position);

    void show_charset_toast();

    bool shift_pressed_alone_;
    unsigned long activation_generation_ = 0;
    ITfContext* edit_context_ = nullptr;
    std::deque<EditSnapshot> pending_edits_;
    bool edit_requested_ = false;
    bool draining_edits_ = false;

    struct KeyInput {
        WPARAM vk;
        LPARAM flags;
        bool ctrl;
        bool shift;
        bool alt;
        std::string text;
        bool rctrl = false;
        bool rshift = false;
        std::string paste_text;
    };
    std::optional<KeyInput> tested_key_;
    unsigned ctrl_keys_ = 0;
    bool ctrl_state_known_ = false;
    unsigned shift_keys_ = 0;
    bool shift_state_known_ = false;

    void initialize_engine_resources();
    void end_composition(TfEditCookie ec);
    void prepare_context(ITfContext* context);
    HRESULT queue_edit(ITfContext* context, const std::string& committed, std::optional<size_t> commit_caret_offset = std::nullopt);
    void execute_edit_session(TfEditCookie ec, ITfContext* context, const EditSnapshot& snapshot);
    static std::string printable_key(WPARAM vk, LPARAM lParam);
    static std::string read_clipboard_utf8();
    void observe_ctrl_key(WPARAM vk, LPARAM flags, bool down);
    void observe_shift_key(WPARAM vk, LPARAM flags, bool down);
    KeyInput capture_key(WPARAM vk, LPARAM flags) const;
    bool would_eat_key(const KeyInput& input) const;
    void update_ui(const POINT& caret_pt, const EditSnapshot& snapshot);
    POINT get_fallback_caret_position() const;

    // 通用外部輸入裝置組字橋接 (External Composition Bridge v1)
    HWND external_bridge_hwnd_ = nullptr;
    bool has_focus_ = false;
    void create_external_bridge_window();
    void destroy_external_bridge_window();
    LRESULT handle_external_bridge(const COPYDATASTRUCT* cds);
    static LRESULT CALLBACK external_bridge_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam);
};

} // namespace eime
