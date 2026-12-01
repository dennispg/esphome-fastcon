#pragma once
#include <cstdint>
#include <cstring>
#include <cstdlib>
#include <fstream>
#include <map>
#include <vector>
namespace esphome {
inline std::map<uint32_t, std::vector<uint8_t>> test_preferences;
inline bool test_storage_ok = true;
inline bool test_fail_done_save = false;
inline std::vector<uint8_t> test_before_done_save;
inline bool test_preferences_loaded = [] {
    const char *path = std::getenv("FASTCON_TEST_PREFERENCES");
    if (!path) return true;
    std::ifstream in(path, std::ios::binary);
    uint32_t count = 0;
    if (in.read(reinterpret_cast<char *>(&count), sizeof(count))) {
        for (uint32_t i = 0; i < count; ++i) {
            uint32_t key = 0, size = 0;
            if (!in.read(reinterpret_cast<char *>(&key), sizeof(key)) || !in.read(reinterpret_cast<char *>(&size), sizeof(size))) break;
            std::vector<uint8_t> bytes(size);
            if (!in.read(reinterpret_cast<char *>(bytes.data()), size)) break;
            test_preferences.emplace(key, std::move(bytes));
        }
    }
    return true;
}();
inline void test_flush_preferences() {
    const char *path = std::getenv("FASTCON_TEST_PREFERENCES");
    if (!path) return;
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    const uint32_t count = static_cast<uint32_t>(test_preferences.size());
    out.write(reinterpret_cast<const char *>(&count), sizeof(count));
    for (const auto &entry : test_preferences) {
        const uint32_t size = static_cast<uint32_t>(entry.second.size());
        out.write(reinterpret_cast<const char *>(&entry.first), sizeof(entry.first));
        out.write(reinterpret_cast<const char *>(&size), sizeof(size));
        out.write(reinterpret_cast<const char *>(entry.second.data()), size);
    }
}
class ESPPreferenceObject {
public:
    uint32_t key = 0;
    template<typename T> bool load(T *out) {
        const auto found = test_preferences.find(key);
        if (found == test_preferences.end() || found->second.size() != sizeof(T)) return false;
        std::memcpy(out, found->second.data(), sizeof(T));
        return true;
    }
    template<typename T> bool save(const T *value) {
        if (!test_storage_ok) return false;
        const auto *bytes = reinterpret_cast<const uint8_t *>(value);
        // DiscoveryRecord phase is byte 14; fail only its terminal DONE save.
        if (key == 1 && sizeof(T) == 280 && bytes[14] == 3) {
            const auto previous = test_preferences.find(key);
            if (previous != test_preferences.end()) test_before_done_save = previous->second;
            if (test_fail_done_save) return false;
        }
        test_preferences[key] = {bytes, bytes + sizeof(T)};
        test_flush_preferences();
        return true;
    }
};
class Preferences {
public:
    template<typename T> ESPPreferenceObject make_preference(uint32_t key, bool) { return {key}; }
    bool sync() { return test_storage_ok; }
};
inline Preferences preferences;
inline Preferences *global_preferences = &preferences;
}
