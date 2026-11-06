#include "module/module.hpp"
// Implementation of non-template methods (stage 3 — filling in to satisfy tests).
// For a header-only / template module this file is NOT needed — delete it and use
// variant B in CMakeLists.txt.
//
// Documentation lives in the HEADER (the contract); keep the .cpp clean — bodies only.

namespace module {

int addNumbers(int x, int y) {
    return x + y;
}

}  // namespace module
