#pragma once

/**
 * \file
 * \brief Public API skeleton of the module — a Doxygen style EXEMPLAR.
 *
 * Copied as the starting point at stage 0. Every declaration from the spec gets a
 * Doxygen block right away: class/struct/enum, every public method, member fields
 * and free (utility) functions. Commands use the backslash form, as in
 * atom/doxygen-example. All descriptions are in ENGLISH. Bodies are compilable
 * stage-1 stubs; logic is added later, documentation is already here. The header
 * describes the CONTRACT; keep the .cpp clean.
 */

#include <cstddef>
#include <stdexcept>
#include <vector>

namespace module {

/**
 * \brief Outcome of a module operation.
 *
 * Enumerates the possible results of a call. Each value is explained next to it
 * with a short `///<` comment.
 */
enum class Status {
    OK,        ///< operation completed successfully
    REJECTED,  ///< input rejected: preconditions violated
    ERROR      ///< internal state error
};

/**
 * \brief <One sentence: what the module does and why>.
 *
 * <2-3 sentences: which problem it solves, what state it holds, which invariants
 * it maintains, in which states it is meaningful. This is a sample — replace it
 * with the description from the spec, keeping the block structure.>
 */
class Module {
public:
    /**
     * \brief Creates an empty module.
     *
     * Initializes the internal storage to empty; has no other effects.
     */
    explicit Module() = default;

    /**
     * \brief Adds an element to the module.
     *
     * Appends the value to the storage. Repeated calls are allowed; there is no
     * invalid input for `int`, so the method does not throw.
     *
     * \param value The value to add.
     */
    void add(int value) {
        (void)value;
        throw std::logic_error("not implemented");
    }

    /**
     * \brief Current number of elements.
     *
     * Does not modify the module state.
     *
     * \return The number of added elements (0 for an empty module).
     */
    std::size_t size() const { return 0; }

private:
    /**
     * \brief Storage of the added elements.
     *
     * Grows on every successful add(); not accessible directly from outside.
     */
    std::vector<int> data_;
};

/**
 * \brief Example of a free (utility) function.
 *
 * Free functions are documented just like methods: \brief in one sentence, then
 * details, \param for each argument and \return for the return value. The
 * definition lives in the .cpp (without repeating the documentation).
 *
 * \param x The first addend.
 * \param y The second addend.
 *
 * \return The sum of `x` and `y`.
 */
int addNumbers(int x, int y);

}  // namespace module
