"""Translated from lib/handlers/control_flow_jumps.js"""
from __future__ import annotations

from depyo.ast_node import (
    ASTBlock,
    ASTCondBlock,
    ASTBinary,
    ASTCompare,
    ASTUnary,
    ASTNone,
    ASTCall,
    ASTName,
    ASTRaise,
    ASTKeyword,
)
from depyo.handlers._util import debug_log, debug_error
from depyo import opcodes as _RJTOpCodes


# 3.11+ inline caches are emitted by the reader as standalone instructions
# (OpCodes.CACHE / opcode 0) sitting between the real ones. The decompiler
# doesn't dispatch them, but anything that walks Instructions[] by index
# needs to skip them or any pattern-match around a "real" prior/next opcode
# breaks on 3.11+.
def prevNonCacheIdx(instructions, startIdx, OpCodes):
    i = startIdx
    while i >= 0:
        instr = instructions[i] if i < len(instructions) else None
        if not instr:
            return -1
        if instr.OpCodeID != OpCodes.CACHE:
            return i
        i -= 1
    return -1


def nextNonCacheIdx(instructions, startIdx, OpCodes):
    i = startIdx
    while i < len(instructions):
        instr = instructions[i]
        if not instr:
            return -1
        if instr.OpCodeID != OpCodes.CACHE:
            return i
        i += 1
    return -1


# Resolve the actual jump target of a conditional/forward jump, mirroring the
# adjustments processJumpOps applies inline: 3.10+ doubles the argument
# (BPO-27129), and 3.12+ (plus the explicitly-forward pop-jumps from 3.11)
# is relative to the next instruction's offset. Several 3.13+ pop-jumps lack
# the HasJumpRelative/Absolute flags, so OpCode.JumpTarget returns 0 for
# them — callers must use this helper instead of reading JumpTarget directly.
def resolveJumpTarget(instr, reader, nextOffset, instructions, instrIdx):
    if instr is None or reader is None:
        return 0
    offs = instr.Argument or 0
    if reader.versionCompare(3, 10) >= 0:
        offs *= 2  # BPO-27129
    OpCodes = _RJTOpCodes.OpCodes
    relativeOps = {v for v in [
        OpCodes.JUMP_IF_FALSE_A, OpCodes.JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_NONE_A, OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
        OpCodes.POP_JUMP_IF_NONE_A, OpCodes.POP_JUMP_IF_NOT_NONE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
    ] if v is not None}
    orPopRelativeOn311 = (reader.versionCompare(3, 11) >= 0
                          and reader.versionCompare(3, 12) < 0
                          and instr.OpCodeID in (OpCodes.JUMP_IF_FALSE_OR_POP_A,
                                                 OpCodes.JUMP_IF_TRUE_OR_POP_A))
    isRelative = (reader.versionCompare(3, 12) >= 0
                  or instr.OpCodeID in relativeOps
                  or orPopRelativeOn311)
    if isRelative:
        if instructions is not None and isinstance(instrIdx, int) and reader.versionCompare(3, 11) >= 0:
            nextRealIdx = nextNonCacheIdx(instructions, instrIdx + 1, OpCodes)
            if nextRealIdx >= 0:
                base = instructions[nextRealIdx].Offset
            elif nextOffset is not None:
                base = nextOffset
            else:
                base = instr.Offset + (instr.Size or 2)
        elif nextOffset is not None:
            base = nextOffset
        else:
            base = instr.Offset + (instr.Size or 2)
        offs += base
    return offs


def isInsideLoop(blocks):
    return any(b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor) for b in blocks)


def findBackwardJump(code, startIndex, currentOffset, backJumpOpcodes):
    instructions = code.Instructions or []
    maxLookahead = 100
    i = startIndex + 1
    while i < len(instructions) and i <= startIndex + maxLookahead:
        instr = instructions[i]
        if not instr:
            break
        if instr.OpCodeID in backJumpOpcodes and instr.JumpTarget <= currentOffset:
            return instr
        # Bail out once we are well past the current conditional to avoid accidental matches.
        if instr.Offset - currentOffset > 300:
            break
        i += 1
    return None


# 3.10-3.13 compile `while C: B` with a DUPLICATED condition:
#
#     <C>; POP_JUMP_IF_FALSE exit      # top entry guard (this instruction)
#   body:
#     <B>
#     <C copy>                          # bottom re-check (duplicate of C)
#     POP_JUMP_IF_TRUE body             # 3.10: conditional loop-back
#     / POP_JUMP_BACKWARD_IF_TRUE body  # 3.11
#     / POP_JUMP_IF_FALSE exit; JUMP_BACKWARD body   # 3.12/3.13
#   exit:
#
# The loop-back targets the body, not the condition, and the bottom condition is
# a verbatim copy of the top, so depyo's back-jump detector either misses it
# (3.11 conditional back-jump) or leaks the copy as `if C: pass` (3.12/3.13).
# Recognise the shape: open a While over the top condition, and register the
# dead [bottom-condition, exit) range so the duplicate + loop-back are skipped.
def tryStartDuplicatedConditionWhile(self, exitOffset, normalizedEnd):
    OpCodes = self.OpCodes
    reader = getattr(getattr(self, 'object', None), 'Reader', None)
    if reader is None or reader.versionCompare(3, 10) < 0 or reader.versionCompare(3, 14) >= 0:
        return False
    instrs = self.code.Instructions or []
    guardIdx = self.code.CurrentInstructionIndex

    def isNoise(op):
        return op in (OpCodes.CACHE, OpCodes.NOT_TAKEN, OpCodes.INSTRUMENTED_NOT_TAKEN_A)

    def backN(fromIdx, n):
        # n-th non-noise index at or before fromIdx (returns idx walking back)
        i = fromIdx
        c = 0
        while i >= 0:
            if i < len(instrs) and instrs[i] and not isNoise(instrs[i].OpCodeID):
                c += 1
                if c == n:
                    return i
            i -= 1
        return -1

    bodyStartIdx = nextNonCacheIdx(instrs, guardIdx + 1, OpCodes)
    # skip NOT_TAKEN too
    bIdx = bodyStartIdx
    while bIdx >= 0 and bIdx < len(instrs) and instrs[bIdx] and isNoise(instrs[bIdx].OpCodeID):
        bIdx = nextNonCacheIdx(instrs, bIdx + 1, OpCodes)
    if bIdx < 0:
        return False
    bodyStartOffset = instrs[bIdx].Offset

    # A conditional loop-back can test either polarity: `while X` re-tests with
    # IF_TRUE -> body, `while not X` with IF_FALSE -> body. Both are loop-backs
    # (they target the body start); the condition-duplication check below is what
    # guards against misfiring on an unrelated conditional jump.
    condLoopBack = [v for v in [
        OpCodes.POP_JUMP_IF_TRUE_A, OpCodes.POP_JUMP_IF_FALSE_A,
        OpCodes.POP_JUMP_BACKWARD_IF_TRUE_A, OpCodes.POP_JUMP_BACKWARD_IF_FALSE_A,
        OpCodes.POP_JUMP_FORWARD_IF_TRUE_A, OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A,
    ] if v is not None]
    uncondLoopBack = [v for v in [
        OpCodes.JUMP_BACKWARD_A, OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A, OpCodes.JUMP_ABSOLUTE_A,
    ] if v is not None]
    backwardOps = [v for v in [
        OpCodes.JUMP_BACKWARD_A, OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
        OpCodes.POP_JUMP_BACKWARD_IF_TRUE_A, OpCodes.POP_JUMP_BACKWARD_IF_FALSE_A,
    ] if v is not None]

    # Resolve a loop-back jump's target. resolveJumpTarget() only *adds* the
    # delta, so it cannot resolve the backward jumps CPython uses for the
    # loop-back (3.11 POP_JUMP_BACKWARD_IF_*, 3.12/3.13 JUMP_BACKWARD). Handle
    # absolute (3.10 POP_JUMP_IF_TRUE / JUMP_ABSOLUTE) and backward-relative here.
    def resolveLoopBackTarget(ins, idx):
        arg = ins.Argument or 0
        if reader.versionCompare(3, 10) >= 0:
            arg *= 2  # BPO-27129 wordcode doubling
        if ins.OpCodeID in backwardOps:
            nextRealIdx = nextNonCacheIdx(instrs, idx + 1, OpCodes)
            base = instrs[nextRealIdx].Offset if nextRealIdx >= 0 else (ins.Offset + (ins.Size or 2))
            return base - arg
        # 3.10 POP_JUMP_IF_TRUE / JUMP_ABSOLUTE are absolute: target = arg (already *2).
        return arg

    # Find the loop-back: a (conditional or unconditional) jump inside the body
    # window whose resolved target is the body start.
    loopBackIdx = -1
    loopBackCond = False
    for i in range(bIdx, len(instrs)):
        ins = instrs[i]
        if not ins or ins.Offset >= exitOffset:
            break
        isC = ins.OpCodeID in condLoopBack
        isU = ins.OpCodeID in uncondLoopBack
        if not isC and not isU:
            continue
        tgt = resolveLoopBackTarget(ins, i)
        if tgt == bodyStartOffset:
            loopBackIdx = i
            loopBackCond = isC
            break
    if loopBackIdx < 0:
        return False

    # The bottom condition's final jump is the loop-back itself when it is
    # conditional, else the non-noise instruction right before the unconditional
    # JUMP_BACKWARD (a POP_JUMP_IF_FALSE -> exit that mirrors the top guard).
    consumerIdx = loopBackIdx if loopBackCond else backN(loopBackIdx - 1, 1)
    if consumerIdx < 0:
        return False

    # The loop condition is a run of value-producing ops (LOAD/COMPARE/CALL/...)
    # ending in the guard jump. Value ops naturally delimit the condition:
    # STORE_*/INPLACE_*/block ops are NOT value ops, so the walk-back stops at the
    # body/pre-loop boundary and never bleeds into surrounding code. (A byte-match
    # that ignores this can over-match when pre-loop code shares a suffix with the
    # body tail, e.g. `i = 0` before a loop ending in `i += 1`.) Compound
    # conditions (`a and b`) whose top is not folded upstream fall through to the
    # existing detector; this handles the common single-expression `while`.
    condValueOps = set(v for v in [
        OpCodes.LOAD_NAME_A, OpCodes.LOAD_FAST_A, OpCodes.LOAD_CONST_A, OpCodes.LOAD_GLOBAL_A,
        OpCodes.LOAD_ATTR_A, OpCodes.LOAD_DEREF_A, OpCodes.LOAD_CLASSDEREF_A, OpCodes.LOAD_METHOD_A,
        OpCodes.LOAD_FAST_CHECK_A, OpCodes.LOAD_FAST_AND_CLEAR_A, OpCodes.LOAD_FAST_LOAD_FAST_A,
        OpCodes.LOAD_FAST_BORROW_A, OpCodes.LOAD_SMALL_INT_A, OpCodes.LOAD_LOCALS,
        OpCodes.COMPARE_OP_A, OpCodes.COMPARE_OP, OpCodes.IS_OP_A, OpCodes.CONTAINS_OP_A,
        OpCodes.BINARY_OP_A, OpCodes.BINARY_OP, OpCodes.BINARY_SUBSCR, OpCodes.BINARY_SUBSCR_A,
        OpCodes.UNARY_NOT, OpCodes.UNARY_NEGATIVE, OpCodes.UNARY_POSITIVE, OpCodes.UNARY_INVERT,
        OpCodes.TO_BOOL, OpCodes.DUP_TOP, OpCodes.DUP_TOP_A, OpCodes.ROT_TWO, OpCodes.ROT_THREE,
        OpCodes.SWAP_A, OpCodes.COPY_A, OpCodes.LOAD_ATTR, OpCodes.CALL_A, OpCodes.CALL_FUNCTION_A,
        OpCodes.KW_NAMES_A, OpCodes.PUSH_NULL, getattr(OpCodes, 'LOAD_METHOD', None),
    ] if v is not None)
    condCount = 0
    ci = guardIdx - 1
    while ci >= 0:
        op = instrs[ci].OpCodeID if (ci < len(instrs) and instrs[ci]) else None
        if op is None:
            break
        if isNoise(op):
            ci -= 1
            continue
        if op not in condValueOps:
            break
        condCount += 1
        ci -= 1
    if condCount == 0:
        return False
    topCondStartIdx = ci + 1

    # The bottom condition is `condCount` value ops ending just before the
    # consumer. Require it to be a verbatim opcode copy of the top condition so
    # this never misfires on an unrelated backward jump.
    bottomCondStartIdx = backN(consumerIdx - 1, condCount)
    if bottomCondStartIdx < 0 or bottomCondStartIdx <= bIdx:
        return False

    # Compare the two condition runs opcode-for-opcode (non-noise).
    def runOps(startIdx, count):
        ops = []
        i = startIdx
        while i < len(instrs) and len(ops) < count:
            if instrs[i] and not isNoise(instrs[i].OpCodeID):
                ops.append(instrs[i].OpCodeID)
            i += 1
        return ops

    topOps = runOps(topCondStartIdx, condCount)
    botOps = runOps(bottomCondStartIdx, condCount)
    if len(topOps) != condCount or len(botOps) != condCount:
        return False
    for k in range(condCount):
        if topOps[k] != botOps[k]:
            return False

    bottomCondOffset = instrs[bottomCondStartIdx].Offset
    if not (bottomCondOffset > bodyStartOffset and bottomCondOffset < exitOffset):
        return False

    # Open the While over the top condition; body is [bodyStart, bottomCond);
    # the duplicate condition + loop-back [bottomCond, exit) is dead.
    whileBlk = ASTCondBlock(ASTBlock.BlockType.While, bodyStartOffset, bottomCondOffset, None, False)
    whileBlk.line = self.code.Current.LineNo
    self.blocks.append(whileBlk)
    self.curBlock = whileBlk
    if getattr(self, 'chainDeadRegions', None) is None:
        self.chainDeadRegions = []
    self.chainDeadRegions.append({'from': bottomCondOffset, 'to': exitOffset})
    return True


# Compound-condition variant of the duplicated-condition while (3.10-3.13).
# See the JS port for the full shape description. Detects a multi-group header,
# opens a While over [bodyStart, bottomStart) with _guardExitRaw set so the
# merge path folds each guard by jump-target geometry; [bottomStart, exit) is dead.
def tryStartCompoundDupWhile(self, exitHint):
    OpCodes = self.OpCodes
    reader = getattr(self.object, "Reader", None)
    if reader is None or reader.versionCompare(3, 10) < 0 or reader.versionCompare(3, 14) >= 0:
        return False
    if isInsideLoop(self.blocks):
        return False
    instrs = self.code.Instructions or []
    guardIdx = self.code.CurrentInstructionIndex

    def isNoise(op):
        return op in (OpCodes.CACHE, OpCodes.NOT_TAKEN, OpCodes.INSTRUMENTED_NOT_TAKEN_A)
    condJumps = set(v for v in [
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
    ] if v is not None)
    backwardOps = set(v for v in [
        OpCodes.JUMP_BACKWARD_A, OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
        OpCodes.POP_JUMP_BACKWARD_IF_TRUE_A, OpCodes.POP_JUMP_BACKWARD_IF_FALSE_A,
    ] if v is not None)
    valueOps = set(v for v in [
        OpCodes.LOAD_NAME_A, OpCodes.LOAD_FAST_A, OpCodes.LOAD_CONST_A, OpCodes.LOAD_GLOBAL_A,
        OpCodes.LOAD_ATTR_A, OpCodes.LOAD_DEREF_A, OpCodes.LOAD_CLASSDEREF_A, OpCodes.LOAD_METHOD_A,
        OpCodes.LOAD_FAST_CHECK_A, OpCodes.LOAD_FAST_AND_CLEAR_A, OpCodes.LOAD_FAST_LOAD_FAST_A,
        OpCodes.LOAD_FAST_BORROW_A, OpCodes.LOAD_FAST_BORROW_LOAD_FAST_BORROW_A, OpCodes.LOAD_SMALL_INT_A,
        OpCodes.COMPARE_OP_A, OpCodes.COMPARE_OP, OpCodes.IS_OP_A, OpCodes.CONTAINS_OP_A,
        OpCodes.BINARY_OP_A, OpCodes.BINARY_OP, OpCodes.BINARY_SUBSCR, OpCodes.BINARY_SUBSCR_A,
        OpCodes.UNARY_NOT, OpCodes.UNARY_NEGATIVE, OpCodes.UNARY_POSITIVE, OpCodes.UNARY_INVERT,
        OpCodes.TO_BOOL, OpCodes.DUP_TOP, OpCodes.DUP_TOP_A, OpCodes.ROT_TWO, OpCodes.ROT_THREE,
        OpCodes.SWAP_A, OpCodes.COPY_A, OpCodes.LOAD_ATTR, OpCodes.CALL_A, OpCodes.CALL_FUNCTION_A,
        OpCodes.CALL_METHOD_A, OpCodes.KW_NAMES_A, OpCodes.PUSH_NULL, getattr(OpCodes, 'LOAD_METHOD', None),
    ] if v is not None)
    sideEffectOps = set(v for v in [
        OpCodes.STORE_FAST_A, OpCodes.STORE_NAME_A, OpCodes.STORE_GLOBAL_A, OpCodes.STORE_DEREF_A,
        OpCodes.STORE_ATTR_A, OpCodes.STORE_ATTR, OpCodes.STORE_SUBSCR, OpCodes.STORE_SUBSCR_A,
        OpCodes.DELETE_FAST_A, OpCodes.DELETE_NAME_A, OpCodes.DELETE_GLOBAL_A, OpCodes.DELETE_DEREF_A,
        OpCodes.DELETE_SUBSCR, OpCodes.POP_TOP, OpCodes.POP_TOP_A, OpCodes.RETURN_VALUE,
        OpCodes.RETURN_VALUE_A, OpCodes.RETURN_CONST_A, OpCodes.RAISE_VARARGS_A, OpCodes.YIELD_VALUE,
        OpCodes.YIELD_VALUE_A, OpCodes.IMPORT_NAME_A, OpCodes.SETUP_FINALLY_A, OpCodes.SETUP_WITH_A,
        OpCodes.SETUP_ASYNC_WITH_A, OpCodes.POP_BLOCK, OpCodes.LIST_APPEND_A, OpCodes.SET_ADD_A,
        OpCodes.MAP_ADD_A, OpCodes.FOR_ITER_A, OpCodes.GET_ITER, OpCodes.STORE_FAST_STORE_FAST_A,
    ] if v is not None)

    def nextRealIdx(frm):
        j = frm
        while j < len(instrs) and instrs[j] and isNoise(instrs[j].OpCodeID):
            j += 1
        return j if (j < len(instrs) and instrs[j]) else -1

    def nextRealOffset(frm):
        j = nextRealIdx(frm)
        return instrs[j].Offset if j >= 0 else None

    def resolveAny(ins, idx):
        arg = (ins.Argument or 0) * 2  # BPO-27129 (3.10+)
        op = ins.OpCodeID
        if op == OpCodes.JUMP_ABSOLUTE_A:
            return arg
        if reader.versionCompare(3, 11) < 0 and op in (OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A):
            return arg  # 3.10 absolute
        base = nextRealOffset(idx + 1)
        if base is None:
            return -1
        return base - arg if op in backwardOps else base + arg

    jumps = []
    i = guardIdx
    while len(jumps) < 8:
        ins = instrs[i] if i < len(instrs) else None
        if not ins or ins.OpCodeID not in condJumps:
            break
        jumps.append({'idx': i, 'target': resolveAny(ins, i), 'op': ins.OpCodeID})
        bodyCandidateIdx = nextRealIdx(i + 1)
        if bodyCandidateIdx < 0:
            break
        k = bodyCandidateIdx
        while k < len(instrs) and instrs[k] and (instrs[k].OpCodeID in valueOps or isNoise(instrs[k].OpCodeID)):
            k += 1
        if k < len(instrs) and instrs[k] and instrs[k].OpCodeID in condJumps and k > bodyCandidateIdx:
            i = k  # another header group
            continue
        break  # run leads into the body
    if len(jumps) < 2:
        return False

    lastGuardIdx = jumps[-1]['idx']
    bodyStartIdx = nextRealIdx(lastGuardIdx + 1)
    if bodyStartIdx < 0:
        return False
    bodyStart = instrs[bodyStartIdx].Offset

    exit_ = 0
    for jm in jumps:
        if jm['target'] == bodyStart:
            continue
        if jm['target'] > bodyStart:
            exit_ = max(exit_, jm['target'])
            continue
        return False  # guard into body interior — not a while header
    if not exit_ or exit_ <= bodyStart:
        return False

    hasLoopBack = False
    j = bodyStartIdx
    while j < len(instrs):
        ins = instrs[j]
        if not ins or ins.Offset >= exit_:
            break
        if (ins.OpCodeID in condJumps or ins.OpCodeID in backwardOps
                or ins.OpCodeID == OpCodes.JUMP_ABSOLUTE_A) and resolveAny(ins, j) == bodyStart:
            hasLoopBack = True
            break
        j += 1
    if not hasLoopBack:
        return False

    lastSideEffectIdx = -1
    j = bodyStartIdx
    while j < len(instrs):
        ins = instrs[j]
        if not ins or ins.Offset >= exit_:
            break
        if ins.OpCodeID in sideEffectOps:
            lastSideEffectIdx = j
        j += 1
    if lastSideEffectIdx < 0:
        return False  # no body side effect -> not this shape
    bottomStartIdx = nextRealIdx(lastSideEffectIdx + 1)
    if bottomStartIdx < 0 or instrs[bottomStartIdx].Offset >= exit_:
        return False
    bottomStart = instrs[bottomStartIdx].Offset
    if not (bottomStart > bodyStart and bottomStart < exit_):
        return False
    if instrs[bottomStartIdx].OpCodeID not in valueOps:
        return False

    whileBlk = ASTCondBlock(ASTBlock.BlockType.While, bodyStart, bottomStart, None, False)
    whileBlk.line = self.code.Current.LineNo
    whileBlk._guardExitRaw = exit_
    self.blocks.append(whileBlk)
    self.curBlock = whileBlk
    if getattr(self, 'chainDeadRegions', None) is None:
        self.chainDeadRegions = []
    self.chainDeadRegions.append({'from': bottomStart, 'to': exit_})
    return True


# Chained-comparison variant of the duplicated-condition while (3.10-3.13).
# Neither dup-while detector fires because the body starts at a JUMP_FORWARD
# target, middle guards target a POP_TOP cleanup, and the loop-back targets the
# body. Gated on the folded nested-ASTCompare condition AND an opcode-for-opcode
# copy of the top chain in the bottom re-test.
def tryStartChainedCompareDupWhile(self, exitRaw, cond):
    OpCodes = self.OpCodes
    reader = getattr(self.object, "Reader", None)
    if reader is None or reader.versionCompare(3, 10) < 0 or reader.versionCompare(3, 14) >= 0:
        return False
    if isInsideLoop(self.blocks):
        return False
    if not (isinstance(cond, ASTCompare) and isinstance(cond.left, ASTCompare)):
        return False

    instrs = self.code.Instructions or []
    guardIdx = self.code.CurrentInstructionIndex
    cur = instrs[guardIdx] if guardIdx < len(instrs) else None
    falseOps = [v for v in [OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
                            OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A] if v is not None]
    if not cur or cur.OpCodeID not in falseOps:
        return False
    if not (exitRaw > cur.Offset):
        return False

    def isNoise(op):
        return op in (OpCodes.CACHE, OpCodes.NOT_TAKEN, OpCodes.INSTRUMENTED_NOT_TAKEN_A)
    condJumps = set(v for v in [
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
    ] if v is not None)
    valueOps = set(v for v in [
        OpCodes.LOAD_NAME_A, OpCodes.LOAD_FAST_A, OpCodes.LOAD_CONST_A, OpCodes.LOAD_GLOBAL_A,
        OpCodes.LOAD_ATTR_A, OpCodes.LOAD_DEREF_A, OpCodes.LOAD_CLASSDEREF_A, OpCodes.LOAD_METHOD_A,
        OpCodes.LOAD_FAST_CHECK_A, OpCodes.LOAD_FAST_AND_CLEAR_A, OpCodes.LOAD_FAST_LOAD_FAST_A,
        OpCodes.LOAD_SMALL_INT_A, OpCodes.COMPARE_OP_A, OpCodes.COMPARE_OP, OpCodes.IS_OP_A,
        OpCodes.CONTAINS_OP_A, OpCodes.BINARY_OP_A, OpCodes.BINARY_OP, OpCodes.BINARY_SUBSCR,
        OpCodes.BINARY_SUBSCR_A, OpCodes.UNARY_NOT, OpCodes.UNARY_NEGATIVE, OpCodes.UNARY_POSITIVE,
        OpCodes.UNARY_INVERT, OpCodes.TO_BOOL, OpCodes.DUP_TOP, OpCodes.DUP_TOP_A, OpCodes.ROT_TWO,
        OpCodes.ROT_THREE, OpCodes.SWAP_A, OpCodes.COPY_A, OpCodes.LOAD_ATTR, OpCodes.CALL_A,
        OpCodes.CALL_FUNCTION_A, OpCodes.CALL_METHOD_A, OpCodes.PUSH_NULL, getattr(OpCodes, 'LOAD_METHOD', None),
        OpCodes.BINARY_ADD, OpCodes.BINARY_SUBTRACT, OpCodes.BINARY_MULTIPLY, OpCodes.BINARY_MODULO,
    ] if v is not None)

    def nextRealIdx(frm):
        j = frm
        while j < len(instrs) and instrs[j] and isNoise(instrs[j].OpCodeID):
            j += 1
        return j if (j < len(instrs) and instrs[j]) else -1

    jfIdx = nextRealIdx(guardIdx + 1)
    if jfIdx < 0 or instrs[jfIdx].OpCodeID != OpCodes.JUMP_FORWARD_A:
        return False
    jf = instrs[jfIdx]
    jfArg = (jf.Argument or 0) * 2  # BPO-27129 (3.10+)
    bodyStart = jf.Offset + (jf.Size or 2) + jfArg
    if not (bodyStart > jf.Offset and bodyStart < exitRaw):
        return False

    def walkBackRun(fromIdx, floorIdx):
        ops = []
        i = fromIdx
        while i > floorIdx and len(ops) < 64:
            op = instrs[i].OpCodeID if (i < len(instrs) and instrs[i]) else None
            if op is None:
                break
            if isNoise(op):
                i -= 1
                continue
            if op not in valueOps and op not in condJumps:
                break
            ops.insert(0, op)
            i -= 1
        return {'ops': ops, 'startIdx': i + 1}

    top = walkBackRun(guardIdx - 1, -1)
    topOps = top['ops']
    hasShare = ((OpCodes.DUP_TOP in topOps and OpCodes.ROT_THREE in topOps) or
                (OpCodes.SWAP_A in topOps and OpCodes.COPY_A in topOps))
    if not hasShare:
        return False

    backwardOps = set(v for v in [OpCodes.JUMP_BACKWARD_A, OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
                                  OpCodes.POP_JUMP_BACKWARD_IF_TRUE_A, OpCodes.POP_JUMP_BACKWARD_IF_FALSE_A]
                      if v is not None)

    def resolveAny(ins, idx):
        arg = (ins.Argument or 0) * 2
        op = ins.OpCodeID
        if op == OpCodes.JUMP_ABSOLUTE_A:
            return arg
        if reader.versionCompare(3, 11) < 0 and op in (OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A):
            return arg  # 3.10 absolute
        j = nextRealIdx(idx + 1)
        if j < 0:
            return -1
        return instrs[j].Offset - arg if op in backwardOps else instrs[j].Offset + arg

    loopBackIdx = -1
    i = jfIdx + 1
    while i < len(instrs):
        ins = instrs[i]
        if not ins or ins.Offset >= exitRaw:
            break
        if ins.Offset <= bodyStart:
            i += 1
            continue
        if (ins.OpCodeID not in condJumps and ins.OpCodeID not in backwardOps
                and ins.OpCodeID != OpCodes.JUMP_ABSOLUTE_A):
            i += 1
            continue
        if resolveAny(ins, i) == bodyStart:
            loopBackIdx = i
            break
        i += 1
    if loopBackIdx < 0:
        return False

    bottom = walkBackRun(loopBackIdx - 1, jfIdx)
    bottomOps = bottom['ops']
    uncondBack = instrs[loopBackIdx].OpCodeID in (OpCodes.JUMP_BACKWARD_A,
                                                  OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
                                                  OpCodes.JUMP_ABSOLUTE_A)
    if uncondBack and bottomOps and bottomOps[-1] in condJumps:
        bottomOps = bottomOps[:-1]
    if len(bottomOps) < 4:
        return False
    if len(bottomOps) > len(topOps):
        return False
    bottomHasShare = ((OpCodes.DUP_TOP in bottomOps and OpCodes.ROT_THREE in bottomOps) or
                      (OpCodes.SWAP_A in bottomOps and OpCodes.COPY_A in bottomOps))
    if not bottomHasShare:
        return False
    topTail = topOps[len(topOps) - len(bottomOps):]
    for k in range(len(bottomOps)):
        if topTail[k] != bottomOps[k]:
            return False
    bottomStart = instrs[bottom['startIdx']].Offset
    if not (bottomStart > bodyStart and bottomStart < exitRaw):
        return False

    whileBlk = ASTCondBlock(ASTBlock.BlockType.While, bodyStart, bottomStart, None, False)
    whileBlk.line = self.code.Current.LineNo
    self.blocks.append(whileBlk)
    self.curBlock = whileBlk
    if getattr(self, 'chainDeadRegions', None) is None:
        self.chainDeadRegions = []
    self.chainDeadRegions.append({'from': bottomStart, 'to': exitRaw})
    return True


# Scan a `while C1 or C2 ...:` loop header from the current conditional jump.
# Returns {'bodyStart', 'exitRaw'} or None. Used when the first header jump
# targets the body (OR), which the plain `offs > backJump.Offset` test misses.
def scanLoopHeaderChain(ctx, backJumpOffset):
    OpCodes = ctx.OpCodes
    reader = getattr(ctx.object, "Reader", None)
    instrs = ctx.code.Instructions or []
    startIdx = ctx.code.CurrentInstructionIndex

    def isNoise(op):
        return op in (OpCodes.CACHE, OpCodes.NOT_TAKEN, OpCodes.INSTRUMENTED_NOT_TAKEN_A)
    condJumps = set(v for v in [
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
    ] if v is not None)
    valueOps = set(v for v in [
        OpCodes.LOAD_NAME_A, OpCodes.LOAD_FAST_A, OpCodes.LOAD_CONST_A, OpCodes.LOAD_GLOBAL_A,
        OpCodes.LOAD_ATTR_A, OpCodes.LOAD_DEREF_A, OpCodes.LOAD_CLASSDEREF_A, OpCodes.LOAD_METHOD_A,
        OpCodes.LOAD_FAST_CHECK_A, OpCodes.LOAD_FAST_AND_CLEAR_A, OpCodes.LOAD_FAST_LOAD_FAST_A,
        OpCodes.LOAD_FAST_BORROW_A, OpCodes.LOAD_FAST_BORROW_LOAD_FAST_BORROW_A, OpCodes.LOAD_SMALL_INT_A,
        OpCodes.COMPARE_OP_A, OpCodes.COMPARE_OP, OpCodes.IS_OP_A, OpCodes.CONTAINS_OP_A,
        OpCodes.BINARY_OP_A, OpCodes.BINARY_OP, OpCodes.BINARY_SUBSCR, OpCodes.BINARY_SUBSCR_A,
        OpCodes.UNARY_NOT, OpCodes.UNARY_NEGATIVE, OpCodes.UNARY_POSITIVE, OpCodes.UNARY_INVERT,
        OpCodes.TO_BOOL, OpCodes.LOAD_ATTR, OpCodes.CALL_A, OpCodes.CALL_FUNCTION_A,
        OpCodes.CALL_METHOD_A, OpCodes.PUSH_NULL, getattr(OpCodes, 'LOAD_METHOD', None),
        OpCodes.BINARY_ADD, OpCodes.BINARY_SUBTRACT, OpCodes.BINARY_MULTIPLY, OpCodes.BINARY_MODULO,
    ] if v is not None)

    jumps = []
    i = startIdx
    maxGroups = 8
    while len(jumps) < maxGroups:
        ins = instrs[i] if i < len(instrs) else None
        if not ins or ins.OpCodeID not in condJumps:
            break
        nxtOff = instrs[i + 1].Offset if (i + 1 < len(instrs) and instrs[i + 1]) else None
        target = resolveJumpTarget(ins, reader, nxtOff, instrs, i)
        j = i + 1
        while j < len(instrs) and instrs[j] and isNoise(instrs[j].OpCodeID):
            j += 1
        if j >= len(instrs) or not instrs[j]:
            break
        jumps.append({'idx': i, 'target': target, 'afterOffset': instrs[j].Offset})
        k = j
        while k < len(instrs) and instrs[k] and (instrs[k].OpCodeID in valueOps or isNoise(instrs[k].OpCodeID)):
            k += 1
        if k < len(instrs) and instrs[k] and instrs[k].OpCodeID in condJumps and k > j:
            i = k
            continue
        break
    if len(jumps) < 2:
        return None

    bodyStart = jumps[-1]['afterOffset']
    exitRaw = 0
    for jm in jumps:
        if jm['target'] == bodyStart:
            continue
        if jm['target'] > backJumpOffset:
            exitRaw = max(exitRaw, jm['target'])
            continue
        return None  # jump into the body interior — not a loop header chain
    if not exitRaw:
        return None
    return {'bodyStart': bodyStart, 'exitRaw': exitRaw}


# Detect a Py2.x (or early-Py3) boolean expression chain rooted at the current
# JUMP_IF_* instruction. An expression chain converges at a value consumer
# (STORE_*, RETURN_*, COMPARE_OP, BINARY_*, UNARY_*, CALL_*, POP_JUMP_IF_*,
# another JUMP_IF_* for nested chains) without crossing block-level opcodes.
# This distinguishes `a = b and c or d` (expression, consumer=STORE_NAME) from
# `if b: pass; if c: pass` (control flow, two separate If blocks).
def isBoolExprChain(ctx):
    OpCodes = ctx.OpCodes
    reader = getattr(getattr(ctx, 'object', None), 'Reader', None)
    chainJumpOps = set(v for v in [
        OpCodes.JUMP_IF_FALSE_A,
        OpCodes.JUMP_IF_TRUE_A,
        OpCodes.JUMP_IF_FALSE_OR_POP_A,
        OpCodes.JUMP_IF_TRUE_OR_POP_A,
        # 3.12+ short-circuit shape uses POP_JUMP_IF_FALSE/TRUE with a COPY 1
        # prefix. The lookahead accepts these unconditionally — the caller
        # (tryStartBoolChain) already validates the COPY 1 prefix on the start
        # instruction, and inner chain jumps will also be COPY-prefixed in any
        # genuine `a and b and c` expression. `if a and b: pass` (no COPY) is
        # a separate control-flow shape and never enters this function.
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
    ] if v is not None)
    valueOps = set(v for v in [
        OpCodes.LOAD_NAME_A, OpCodes.LOAD_FAST_A, OpCodes.LOAD_CONST_A,
        OpCodes.LOAD_GLOBAL_A, OpCodes.LOAD_ATTR_A, OpCodes.LOAD_DEREF_A,
        OpCodes.LOAD_CLASSDEREF_A, OpCodes.LOAD_CLOSURE_A,
        OpCodes.LOAD_FAST_CHECK_A, OpCodes.LOAD_FAST_AND_CLEAR_A,
        OpCodes.LOAD_FAST_LOAD_FAST_A,
        OpCodes.LOAD_LOCALS, OpCodes.LOAD_BUILD_CLASS,
        OpCodes.POP_TOP, OpCodes.POP_TOP_A,
        OpCodes.DUP_TOP, OpCodes.DUP_TOP_A, OpCodes.ROT_TWO, OpCodes.ROT_THREE, OpCodes.ROT_FOUR,
        OpCodes.COPY_A, OpCodes.SWAP_A,
        OpCodes.COMPARE_OP, OpCodes.COMPARE_OP_A,
        OpCodes.UNARY_POSITIVE, OpCodes.UNARY_NEGATIVE, OpCodes.UNARY_NOT, OpCodes.UNARY_INVERT, OpCodes.UNARY_CONVERT,
        OpCodes.BINARY_ADD, OpCodes.BINARY_SUBTRACT, OpCodes.BINARY_MULTIPLY, OpCodes.BINARY_DIVIDE,
        OpCodes.BINARY_TRUE_DIVIDE, OpCodes.BINARY_FLOOR_DIVIDE, OpCodes.BINARY_MODULO, OpCodes.BINARY_POWER,
        OpCodes.BINARY_LSHIFT, OpCodes.BINARY_RSHIFT, OpCodes.BINARY_AND, OpCodes.BINARY_OR, OpCodes.BINARY_XOR,
        OpCodes.BINARY_SUBSCR, OpCodes.BINARY_SUBSCR_A,
        OpCodes.BINARY_OP_A, OpCodes.BINARY_OP,
        OpCodes.BINARY_MATRIX_MULTIPLY,
        OpCodes.IS_OP_A, OpCodes.CONTAINS_OP_A,
        # 3.13+ inserts TO_BOOL between COPY 1 and the pop-jump; 3.14 inserts
        # NOT_TAKEN immediately after the jump. Both are stack-preserving from
        # the decompiler's view, so they belong with value-level ops here.
        OpCodes.TO_BOOL, OpCodes.NOT_TAKEN, OpCodes.INSTRUMENTED_NOT_TAKEN_A,
        # 3.11+ CACHE entries sit interleaved between real opcodes; they
        # affect nothing semantically but must not break chain detection.
        OpCodes.CACHE,
    ] if v is not None)
    consumerOps = set(v for v in [
        OpCodes.STORE_NAME_A, OpCodes.STORE_FAST_A, OpCodes.STORE_GLOBAL_A,
        OpCodes.STORE_DEREF_A, OpCodes.STORE_ATTR_A,
        OpCodes.STORE_SUBSCR, OpCodes.STORE_SUBSCR_A,
        OpCodes.RETURN_VALUE, OpCodes.RETURN_VALUE_A, OpCodes.RETURN_CONST_A,
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_NONE_A, OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
        OpCodes.POP_JUMP_BACKWARD_IF_NONE_A, OpCodes.POP_JUMP_BACKWARD_IF_NOT_NONE_A,
        OpCodes.POP_JUMP_IF_NONE_A, OpCodes.POP_JUMP_IF_NOT_NONE_A,
        OpCodes.CALL_FUNCTION_A, OpCodes.CALL_FUNCTION_KW_A, OpCodes.CALL_FUNCTION_EX_A,
        OpCodes.CALL_A, OpCodes.CALL_KW_A, OpCodes.CALL_METHOD_A,
        OpCodes.PRINT_ITEM, OpCodes.PRINT_ITEM_TO, OpCodes.PRINT_EXPR,
    ] if v is not None)

    startIdx = ctx.code.CurrentInstructionIndex
    instructions = ctx.code.Instructions or []
    if startIdx >= len(instructions) or not instructions[startIdx] or instructions[startIdx].OpCodeID not in chainJumpOps:
        return False

    startNext = instructions[startIdx + 1] if startIdx + 1 < len(instructions) else None
    maxTarget = resolveJumpTarget(instructions[startIdx], reader,
                                  startNext.Offset if startNext is not None else None,
                                  instructions, startIdx)
    if not maxTarget or maxTarget <= instructions[startIdx].Offset:
        return False

    maxLookahead = 64
    i = startIdx + 1
    while i < len(instructions) and i - startIdx <= maxLookahead:
        instr = instructions[i]
        if not instr:
            return False
        # Reached convergence offset - inspect what's there
        if instr.Offset >= maxTarget:
            # Another JUMP_IF_* at the convergence -> nested chain continuation
            if instr.OpCodeID in chainJumpOps:
                return True
            if instr.OpCodeID in consumerOps:
                return True
            # POP_TOP at convergence = control flow cleanup (if-body), not expression.
            if instr.OpCodeID == OpCodes.POP_TOP or instr.OpCodeID == OpCodes.POP_TOP_A:
                return False
            # Any value op at the convergence means expression continues
            if instr.OpCodeID in valueOps:
                return True
            return False
        # Extend the chain by further JUMP_IF_* targets
        if instr.OpCodeID in chainJumpOps:
            innerNext = instructions[i + 1] if i + 1 < len(instructions) else None
            innerTarget = resolveJumpTarget(instr, reader,
                                            innerNext.Offset if innerNext is not None else None,
                                            instructions, i)
            if innerTarget > maxTarget:
                maxTarget = innerTarget
            i += 1
            continue
        # Only value-level opcodes allowed inside the chain window
        if instr.OpCodeID not in valueOps:
            return False
        i += 1
    return False


# Frame-based reconstruction of Py2.x (and early-Py3) boolean expression chains.
def resolveBoolChainFrames(ctx, atOffset):
    if not getattr(ctx, 'boolChainStack', None) or len(ctx.boolChainStack) == 0:
        return
    while len(ctx.boolChainStack) > 0:
        frame = ctx.boolChainStack[-1]
        if frame['target'] > atOffset:
            break
        ctx.boolChainStack.pop()
        if len(ctx.dataStack) == 0:
            # Stack underflow means we misread the chain; drop remaining frames
            ctx.boolChainStack = []
            return
        rhs = ctx.dataStack.pop()
        op = (ASTBinary.BinOp.LogicalAnd if frame['op'] == 'AND'
              else ASTBinary.BinOp.LogicalOr)
        combined = ASTBinary(frame['lhs'], rhs, op)
        combined.line = ctx.code.Current.LineNo if ctx.code.Current is not None else 0
        ctx.dataStack.append(combined)


def tryStartBoolChain(ctx):
    OpCodes = ctx.OpCodes
    if ctx.inMatchPattern:
        return False
    if len(ctx.dataStack) == 0:
        return False

    cur = ctx.code.Current
    curOp = cur.OpCodeID

    # Three bytecode shapes for short-circuit boolean expressions:
    #   peek  — Py2.x / early-Py3: JUMP_IF_FALSE/TRUE_A + POP_TOP fall-through.
    #   orpop — 3.10/3.11: JUMP_IF_FALSE/TRUE_OR_POP_A pops on fall-through itself.
    #   copy  — 3.12+: LOAD; COPY 1; [TO_BOOL;] POP_JUMP_IF_FALSE/TRUE; [NOT_TAKEN;] POP_TOP; ...
    peekJumps = [v for v in [OpCodes.JUMP_IF_FALSE_A, OpCodes.JUMP_IF_TRUE_A] if v is not None]
    orPopJumps = [v for v in [OpCodes.JUMP_IF_FALSE_OR_POP_A, OpCodes.JUMP_IF_TRUE_OR_POP_A] if v is not None]
    popJumps = [v for v in [
        OpCodes.POP_JUMP_IF_FALSE_A, OpCodes.POP_JUMP_IF_TRUE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A, OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
    ] if v is not None]

    reader = getattr(getattr(ctx, 'object', None), 'Reader', None)
    mode = None
    if curOp in peekJumps:
        mode = 'peek'
    elif curOp in orPopJumps and reader is not None and reader.versionCompare(3, 10) >= 0:
        # Pre-3.10 _OR_POP is already reconstructed by the existing AND/OR
        # merge path; intercepting it there causes double-wrapping in 2.7-3.9.
        mode = 'orpop'
    elif curOp in popJumps:
        instructions_p = ctx.code.Instructions or []
        curIdx_p = ctx.code.CurrentInstructionIndex
        # 3.11+ wedges CACHE entries between TO_BOOL/COPY and the pop-jump.
        prevIdx = prevNonCacheIdx(instructions_p, curIdx_p - 1, OpCodes)
        if prevIdx < 0:
            return False
        prev = instructions_p[prevIdx]
        copyInstr = prev
        if prev.OpCodeID == OpCodes.TO_BOOL:
            copyIdx = prevNonCacheIdx(instructions_p, prevIdx - 1, OpCodes)
            if copyIdx < 0:
                return False
            copyInstr = instructions_p[copyIdx]
        if copyInstr.OpCodeID != OpCodes.COPY_A or copyInstr.Argument != 1:
            return False
        if len(ctx.dataStack) < 2:
            return False
        mode = 'copy'
    else:
        return False

    if not isBoolExprChain(ctx):
        return False

    instructionsAll = ctx.code.Instructions or []
    curIdxAll = ctx.code.CurrentInstructionIndex
    if mode == 'peek':
        rawTarget = cur.JumpTarget
    else:
        nxt = ctx.code.Next
        rawTarget = resolveJumpTarget(cur, reader,
                                      nxt.Offset if nxt is not None else None,
                                      instructionsAll, curIdxAll)
    if not rawTarget or rawTarget <= cur.Offset:
        return False

    isFalseJump = curOp in (
        OpCodes.JUMP_IF_FALSE_A,
        OpCodes.JUMP_IF_FALSE_OR_POP_A,
        OpCodes.POP_JUMP_IF_FALSE_A,
        OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
        OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A,
    )

    target = rawTarget
    instructions = ctx.code.Instructions or []
    curIdx = ctx.code.CurrentInstructionIndex
    peekChainOps = set(v for v in [OpCodes.JUMP_IF_FALSE_A, OpCodes.JUMP_IF_TRUE_A] if v is not None)
    popOps = set(v for v in [OpCodes.POP_TOP, OpCodes.POP_TOP_A] if v is not None)
    rawTargetIdx = -1
    for idx, ins in enumerate(instructions):
        if ins and ins.Offset == rawTarget:
            rawTargetIdx = idx
            break
    if (rawTargetIdx > curIdx + 1
            and instructions[rawTargetIdx] is not None
            and instructions[rawTargetIdx].OpCodeID in popOps):
        i = rawTargetIdx - 1
        while i > curIdx:
            instr = instructions[i]
            if not instr:
                break
            if mode == 'peek' and instr.OpCodeID in peekChainOps and instr.JumpTarget >= rawTarget:
                target = instr.Offset
                break
            if mode == 'copy' and instr.OpCodeID in popJumps:
                innerNext = instructions[i + 1] if i + 1 < len(instructions) else None
                innerTarget = resolveJumpTarget(instr, reader,
                                                innerNext.Offset if innerNext is not None else None,
                                                instructions, i)
                if innerTarget < rawTarget:
                    break
                j = prevNonCacheIdx(instructions, i - 1, OpCodes)
                if j < 0:
                    break
                if instructions[j].OpCodeID == OpCodes.TO_BOOL:
                    j = prevNonCacheIdx(instructions, j - 1, OpCodes)
                    if j < 0:
                        break
                if (instructions[j].OpCodeID == OpCodes.COPY_A
                        and instructions[j].Argument == 1):
                    target = instructions[j].Offset
                break
            i -= 1

    if mode == 'copy':
        ctx.dataStack.pop()
        lhs = ctx.dataStack.pop()
    else:
        lhs = ctx.dataStack.pop()
    if not hasattr(ctx, 'boolChainStack') or ctx.boolChainStack is None:
        ctx.boolChainStack = []
    ctx.boolChainStack.append({'target': target, 'op': 'AND' if isFalseJump else 'OR', 'lhs': lhs})

    if mode in ('peek', 'copy'):
        # 3.11+ has CACHE entries trailing the pop-jump and the POP_TOP. 3.14
        # also inserts NOT_TAKEN between them. Advance past whichever sit
        # between us and the POP_TOP that pops the duplicated value.
        def advancePast(predicate):
            instructions_a = ctx.code.Instructions or []
            targetIdx = nextNonCacheIdx(instructions_a, ctx.code.CurrentInstructionIndex + 1, OpCodes)
            if targetIdx < 0:
                return False
            instr_a = instructions_a[targetIdx]
            if not predicate(instr_a):
                return False
            ctx.code.GoNext(targetIdx - ctx.code.CurrentInstructionIndex)
            return True

        advancePast(lambda i: i.OpCodeID == OpCodes.NOT_TAKEN
                              or i.OpCodeID == OpCodes.INSTRUMENTED_NOT_TAKEN_A)
        advancePast(lambda i: i.OpCodeID == OpCodes.POP_TOP
                              or i.OpCodeID == OpCodes.POP_TOP_A)
    return True


def tryStartConditionalExpression(ctx, cond, falseOffset):
    if not cond or falseOffset <= ctx.code.Current.Offset:
        return False
    falseIdx = ctx.code.GetIndexByOffset(falseOffset)
    if falseIdx < 0:
        return False

    storeOps = set(v for v in [
        ctx.OpCodes.STORE_FAST_A,
        ctx.OpCodes.STORE_NAME_A,
        ctx.OpCodes.STORE_GLOBAL_A,
        ctx.OpCodes.STORE_DEREF_A,
        ctx.OpCodes.STORE_ATTR_A,
        ctx.OpCodes.STORE_SUBSCR,
        ctx.OpCodes.STORE_SUBSCR_A,
        ctx.OpCodes.POP_TOP,
        ctx.OpCodes.POP_TOP_A,
        ctx.OpCodes.RETURN_VALUE,
        ctx.OpCodes.RETURN_VALUE_A,
        ctx.OpCodes.RETURN_CONST_A,
        ctx.OpCodes.RAISE_VARARGS_A,
    ] if v is not None)
    blockOpeners = set(v for v in [
        ctx.OpCodes.SETUP_EXCEPT_A,
        ctx.OpCodes.SETUP_FINALLY_A,
        ctx.OpCodes.SETUP_LOOP_A,
        ctx.OpCodes.SETUP_WITH_A,
        ctx.OpCodes.SETUP_ASYNC_WITH_A,
        ctx.OpCodes.FOR_ITER_A,
    ] if v is not None)

    joinInstr = None
    joinIdx = -1
    for i in range(ctx.code.CurrentInstructionIndex + 1, falseIdx):
        instr = ctx.code.Instructions[i]
        if not instr:
            continue
        if instr.OpCodeID in blockOpeners:
            return False
        if instr.OpCodeID in (ctx.OpCodes.JUMP_FORWARD_A, ctx.OpCodes.JUMP_ABSOLUTE_A):
            prev = ctx.code.Instructions[i - 1] if i - 1 >= 0 else None
            if prev and prev.OpCodeID in storeOps:
                return False
            target = instr.JumpTarget if instr.JumpTarget is not None else -1
            if target > falseOffset and target <= falseOffset + 50:
                joinInstr = instr
                joinIdx = i
                break

    if not joinInstr:
        return False

    # Inside a loop, `if cond: break` compiles to POP_JUMP -> loop-back plus a
    # JUMP_FORWARD that escapes the loop, which looks exactly like a ternary's
    # (false-jump, join-jump) pair. A real ternary keeps both targets *inside*
    # the loop body; if the false path or the join escapes to/past the loop end,
    # this is break/continue control flow, not a value join.
    # joinInstr.JumpTarget is not reliable for relative forward jumps on 3.11+
    # (it omits the cache-adjusted base). Resolve the real join target locally:
    # JUMP_FORWARD is relative-forward on all versions; JUMP_ABSOLUTE is absolute.
    _jreader = getattr(getattr(ctx, 'object', None), 'Reader', None)
    _jarg = joinInstr.Argument or 0
    if _jreader is not None and _jreader.versionCompare(3, 10) >= 0:
        _jarg *= 2
    if joinInstr.OpCodeID == ctx.OpCodes.JUMP_ABSOLUTE_A:
        resolvedJoin = _jarg
    else:
        _instrs = ctx.code.Instructions
        _j = joinIdx + 1
        while _j < len(_instrs) and _instrs[_j] and _instrs[_j].OpCodeID == ctx.OpCodes.CACHE:
            _j += 1
        _base = (_instrs[_j].Offset if (_j < len(_instrs) and _instrs[_j])
                 else (joinInstr.Offset + (joinInstr.Size or 2)))
        resolvedJoin = _base + _jarg
    _loopTypes = (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor)
    for bi in range(len(ctx.blocks) - 1, -1, -1):
        b = ctx.blocks[bi]
        if b.blockType not in _loopTypes:
            continue
        if b.end > 0 and (falseOffset >= b.end or resolvedJoin >= b.end):
            return False
        break  # only the innermost enclosing loop matters

    if not hasattr(ctx, 'pendingConditionalExprs') or ctx.pendingConditionalExprs is None:
        ctx.pendingConditionalExprs = []
    ctx.pendingConditionalExprs.append({
        'cond': cond,
        'falseOffset': falseOffset,
        'joinOffset': joinInstr.JumpTarget,
        'trueValue': None,
        'startOffset': ctx.code.Current.Offset,
    })
    return True


def captureTrueBranchForConditional(ctx):
    if not getattr(ctx, 'pendingConditionalExprs', None):
        return False
    target = ctx.code.Current.JumpTarget
    pending = None
    for p in ctx.pendingConditionalExprs:
        if p['joinOffset'] == target:
            pending = p
            break
    if not pending:
        return False
    if not len(ctx.dataStack):
        return False
    blockOpeners = set(v for v in [
        ctx.OpCodes.SETUP_EXCEPT_A,
        ctx.OpCodes.SETUP_FINALLY_A,
        ctx.OpCodes.SETUP_LOOP_A,
        ctx.OpCodes.SETUP_WITH_A,
        ctx.OpCodes.SETUP_ASYNC_WITH_A,
        ctx.OpCodes.FOR_ITER_A,
    ] if v is not None)
    startIdx = ctx.code.GetIndexByOffset(pending['startOffset'])
    curIdx = ctx.code.CurrentInstructionIndex
    if startIdx >= 0:
        for i in range(startIdx + 1, curIdx):
            instr = ctx.code.Instructions[i]
            if instr and instr.OpCodeID in blockOpeners:
                return False
    pending['trueValue'] = ctx.dataStack.pop()
    return True


def handleJumpIfFalseA(self):
    processJumpOps(self)


def handleJumpIfTrueA(self):
    processJumpOps(self)


def handleJumpIfFalseOrPopA(self):
    processJumpOps(self)


def handleJumpIfTrueOrPopA(self):
    processJumpOps(self)


def handlePopJumpIfFalseA(self):
    processJumpOps(self)


def handlePopJumpIfTrueA(self):
    processJumpOps(self)


def handlePopJumpForwardIfFalseA(self):
    processJumpOps(self)


def handlePopJumpForwardIfTrueA(self):
    processJumpOps(self)


def handlePopJumpForwardIfNoneA(self):
    processJumpOps(self)


def handlePopJumpForwardIfNotNoneA(self):
    processJumpOps(self)


def handlePopJumpBackwardIfNoneA(self):
    processJumpOps(self)


def handlePopJumpBackwardIfNotNoneA(self):
    processJumpOps(self)


def handlePopJumpIfNoneA(self):
    processJumpOps(self)


def handlePopJumpIfNotNoneA(self):
    processJumpOps(self)


def handleInstrumentedPopJumpIfFalseA(self):
    processJumpOps(self)


def handleInstrumentedPopJumpIfTrueA(self):
    processJumpOps(self)


def handleInstrumentedPopJumpIfNoneA(self):
    processJumpOps(self)


def handleInstrumentedPopJumpIfNotNoneA(self):
    processJumpOps(self)


def processJumpOps(self):
    if self.skipNextJump:
        self.skipNextJump = False
        # skipNextJump is only ever armed by the chained-compare fold, so this
        # jump is a chain's short-circuit. Record its target: it is where the
        # compiler duplicated the block tail (POP_TOP + a copy of the body) on
        # 3.10-3.12. consumeChainedCompareEpilogue uses it to drop that dead
        # region for inline (raise/return) chain-guard bodies.
        nxt0 = self.code.Next
        self.chainSkipTarget = resolveJumpTarget(
            self.code.Current, getattr(self.object, "Reader", None),
            nxt0.Offset if nxt0 is not None else None,
            self.code.Instructions or [], self.code.CurrentInstructionIndex)
        nxt = self.code.Next
        if nxt is not None and nxt.OpCodeID == self.OpCodes.POP_TOP:
            self.code.GoNext()
        return

    if tryStartBoolChain(self):
        return

    def wrapNoneComparison(expectNone):
        value = self.dataStack.pop()
        cmp = ASTCompare(
            value,
            ASTNone(),
            ASTCompare.CompareOp.Is if expectNone else ASTCompare.CompareOp.IsNot,
        )
        cmp.line = self.code.Current.LineNo
        self.dataStack.append(cmp)

    jumpIfNotNoneOpcodes = [
        self.OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
    ]

    jumpIfNoneOpcodes = [
        self.OpCodes.POP_JUMP_FORWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_IF_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A,
    ]

    if self.code.Current.OpCodeID in jumpIfNoneOpcodes:
        wrapNoneComparison(True)
    elif self.code.Current.OpCodeID in jumpIfNotNoneOpcodes:
        wrapNoneComparison(False)

    if self.inMatchPattern:
        self.debug(f"[processJumpOps] Inside match statement - tracking pattern instead of creating if block")

        if self.code.Current.OpCodeID in (
            self.OpCodes.POP_JUMP_IF_FALSE_A,
            self.OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
            self.OpCodes.POP_JUMP_IF_TRUE_A,
            self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
            self.OpCodes.POP_JUMP_FORWARD_IF_NONE_A,
            self.OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
            self.OpCodes.POP_JUMP_BACKWARD_IF_NONE_A,
            self.OpCodes.POP_JUMP_BACKWARD_IF_NOT_NONE_A,
            self.OpCodes.POP_JUMP_IF_NONE_A,
            self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
            self.OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A,
            self.OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
            self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A,
            self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
        ):
            self.dataStack.pop()

        return

    chainJumpOps = [v for v in [
        self.OpCodes.JUMP_IF_FALSE_A,
        self.OpCodes.JUMP_IF_TRUE_A,
        self.OpCodes.JUMP_IF_FALSE_OR_POP_A,
        self.OpCodes.JUMP_IF_TRUE_OR_POP_A,
    ] if v is not None]
    keepOpenForChain = (self.code.Current.OpCodeID in chainJumpOps
                        and self.curBlock.size == 0
                        and self.curBlock.end == self.code.Current.Offset
                        and self.curBlock.blockType in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif, ASTBlock.BlockType.While)
                        and isBoolExprChain(self))

    while (not keepOpenForChain
           and self.curBlock.end > 0
           and self.curBlock.end <= self.code.Current.Offset
           and self.curBlock.blockType != ASTBlock.BlockType.Main
           and len(self.blocks) > 1):

        debug_log(f"[processJumpOps] Closing ended block {self.curBlock.type_str}({self.curBlock.start}-{self.curBlock.end}) at offset {self.code.Current.Offset}")

        closedBlock = self.blocks.pop()
        self.curBlock = self.blocks.top()
        self.curBlock.append(closedBlock)

        debug_log(f"  -> Appended to {self.curBlock.type_str}({self.curBlock.start}-{self.curBlock.end}), now has {len(self.curBlock.nodes)} nodes")

    if self.ignoreNextConditional:
        self.ignoreNextConditional = False
        baseDepth = self.cleanupStackDepth if self.cleanupStackDepth else len(self.dataStack)
        while len(self.dataStack) >= baseDepth:
            self.dataStack.pop()
        self.cleanupStackDepth = None
        return

    cond = self.dataStack.top()
    ifblk = None
    popped = ASTCondBlock.InitCondition.Uninited

    if self.code.Current.OpCodeID in (
        self.OpCodes.POP_JUMP_IF_FALSE_A,
        self.OpCodes.POP_JUMP_IF_TRUE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_IF_NONE_A,
        self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
    ):
        # Pop condition before the jump
        self.dataStack.pop()
        popped = ASTCondBlock.InitCondition.PrePopped
    elif self.code.Current.OpCodeID in (
        self.OpCodes.JUMP_IF_FALSE_OR_POP_A,
        self.OpCodes.JUMP_IF_TRUE_OR_POP_A,
        self.OpCodes.JUMP_IF_FALSE_A,
        self.OpCodes.JUMP_IF_TRUE_A,
    ):
        # Pop condition only if condition is met
        self.dataStack.pop()
        popped = ASTCondBlock.InitCondition.Popped

    # "Jump if true" means "Jump if not false"
    neg = self.code.Current.OpCodeID in (
        self.OpCodes.JUMP_IF_TRUE_A, self.OpCodes.JUMP_IF_TRUE_OR_POP_A,
        self.OpCodes.POP_JUMP_IF_TRUE_A, self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_TRUE_A, self.OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
    )

    offs = self.code.Current.Argument
    if self.object.Reader.versionCompare(3, 10) >= 0:
        offs *= 2  # BPO-27129
    if (self.object.Reader.versionCompare(3, 12) >= 0
            or self.code.Current.OpCodeID in (
                self.OpCodes.JUMP_IF_FALSE_A, self.OpCodes.JUMP_IF_TRUE_A,
                self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A, self.OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
                self.OpCodes.POP_JUMP_FORWARD_IF_NONE_A, self.OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
                self.OpCodes.POP_JUMP_IF_NONE_A, self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
                self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A, self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
            )):
        # Offset is relative in these cases. 3.11+ emits CACHE pseudo-instructions
        # after some jumps; CPython measures the relative target from the next
        # *real* instruction, so skip CACHE entries when choosing the base.
        # 3.13/3.14 put a cache after POP_JUMP_IF_*, which otherwise shortens the
        # if-block by 2 bytes and hoists a single-statement body (raise/return)
        # out of the block as a `pass` + dangling statement.
        nxt = self.code.Next
        base = nxt.Offset if nxt is not None else 0
        if self.object.Reader.versionCompare(3, 11) >= 0:
            instrs = self.code.Instructions or []
            ni = nextNonCacheIdx(instrs, self.code.CurrentInstructionIndex + 1, self.OpCodes)
            if ni >= 0:
                base = instrs[ni].Offset
        offs += base

    rawJumpTarget = offs  # target before block end normalization
    offs = self.code.FindEndOfBlock(offs)[0]

    condJumpOpcodes = set([
        self.OpCodes.POP_JUMP_IF_FALSE_A,
        self.OpCodes.POP_JUMP_IF_TRUE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_FALSE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_FORWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NONE_A,
        self.OpCodes.POP_JUMP_BACKWARD_IF_NOT_NONE_A,
        self.OpCodes.POP_JUMP_IF_NONE_A,
        self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_FALSE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_TRUE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NONE_A,
        self.OpCodes.INSTRUMENTED_POP_JUMP_IF_NOT_NONE_A,
    ])
    backJumpOpcodes = [
        self.OpCodes.JUMP_ABSOLUTE_A,
        self.OpCodes.JUMP_BACKWARD_A,
        self.OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
    ]

    # Python 3.8+ while-loops no longer emit SETUP_LOOP; detect via backward jumps.
    if (not self.inMatchPattern
            and self.code.Current.OpCodeID in condJumpOpcodes
            and not isInsideLoop(self.blocks)):
        # 3.10-3.13 compile `while C: B` as a top entry-guard (`C; POP_JUMP_IF_FALSE
        # exit`) + body + a DUPLICATED condition + a loop-back to the body start.
        # Try that shape first; it needs the duplicate bottom condition dropped.
        dupWhile = (tryStartCompoundDupWhile(self, rawJumpTarget)
                    or tryStartChainedCompareDupWhile(self, rawJumpTarget, cond)
                    or tryStartDuplicatedConditionWhile(self, rawJumpTarget, offs))
        if not dupWhile:
            backJump = findBackwardJump(self.code, self.code.CurrentInstructionIndex, self.code.Current.Offset, backJumpOpcodes)
            if backJump:
                loopEnd = 0
                exitRaw = 0
                if offs > backJump.Offset:
                    # First header jump targets the loop exit (single condition, or
                    # the AND shape): body extends past the backward jump target.
                    loopEnd = offs
                    exitRaw = rawJumpTarget
                elif self.object.Reader.versionCompare(3, 8) >= 0:
                    # First header jump targets the body (`while a or b:`): the
                    # exit is a LATER header jump's target. Chain-scan the header.
                    hdr = scanLoopHeaderChain(self, backJump.Offset)
                    if hdr and rawJumpTarget == hdr['bodyStart']:
                        loopEnd = self.code.FindEndOfBlock(hdr['exitRaw'])[0]
                        exitRaw = hdr['exitRaw']
                if loopEnd > backJump.Offset:
                    loopStart = backJump.JumpTarget
                    whileBlk = ASTCondBlock(ASTBlock.BlockType.While, loopStart, loopEnd, None, False)
                    whileBlk.line = self.code.Current.LineNo
                    # Target-geometry header folding is a 3.8+ shape.
                    if self.object.Reader.versionCompare(3, 8) >= 0:
                        whileBlk._guardExitRaw = exitRaw
                    self.blocks.append(whileBlk)
                    self.curBlock = whileBlk

    # Conditional `break` in an infinite loop: `while True: … if c: break`
    # compiles the guard as a single POP_JUMP_IF_*/exit with no separate
    # JUMP_FORWARD, so the jump target is past the loop's back-edge (the loop
    # exit). Scoped to infinite loops (condition == None).
    if (not self.inMatchPattern
            and self.code.Current.OpCodeID in condJumpOpcodes
            and isInsideLoop(self.blocks)
            and (self.curBlock.blockType != ASTBlock.BlockType.While or self.curBlock.inited)):
        loop = None
        for bi in range(len(self.blocks) - 1, -1, -1):
            b = self.blocks[bi]
            if b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor):
                loop = b
                break
        if (loop and loop.blockType == ASTBlock.BlockType.While
                and loop.inited and loop.condition is None and loop.end > 0
                and self.code.Current.Offset < loop.end and rawJumpTarget > loop.end):
            # `if <cond>: break`. Jump taken (→ exit) when the guard fires, so the
            # keyword is break and the polarity is the opposite of the fall-through
            # `if`. The condition was already popped above.
            nxt = self.code.Next
            brkIf = ASTCondBlock(ASTBlock.BlockType.If, self.code.Current.Offset,
                                 nxt.Offset if nxt is not None else None, cond, not neg)
            brkIf.line = self.code.Current.LineNo
            if popped:
                brkIf.init(popped)
            brkIf.append(ASTKeyword(ASTKeyword.Word.Break))
            self.curBlock.append(brkIf)
            return
        elif (self.object.Reader.versionCompare(3, 8) >= 0
              and self.object.Reader.versionCompare(3, 10) < 0
              and loop and loop.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For)
              and loop.inited
              and rawJumpTarget == loop.start
              and self.code.Next is not None
              and self.code.Next.OpCodeID == self.OpCodes.JUMP_ABSOLUTE_A
              and (self.code.Next.Argument or 0) > self.code.Next.Offset):
            # 3.8/3.9 bottom test: `if c: break` as the LAST loop-body statement
            # compiles to a backward conditional jump to the loop top with the
            # break's JUMP_ABSOLUTE→exit falling through. Jump taken (→ top)
            # continues the loop, fall-through breaks, so the If keeps the raw
            # polarity (IF_FALSE → `if c: break`, IF_TRUE → `if not c: break`).
            nxt = self.code.Next
            brkIf = ASTCondBlock(ASTBlock.BlockType.If, self.code.Current.Offset,
                                 nxt.Offset if nxt is not None else None, cond, neg)
            brkIf.line = self.code.Current.LineNo
            if popped:
                brkIf.init(popped)
            brkIf.append(ASTKeyword(ASTKeyword.Word.Break))
            self.curBlock.append(brkIf)
            # The break's JUMP_ABSOLUTE (and the dead loop-back after it) are
            # represented by the `break` keyword — skip.
            F = self.code.Next
            deadTo = F.Offset + (F.Size or 2)
            afterIdx = self.code.CurrentInstructionIndex + 2
            _instrs = self.code.Instructions or []
            after = _instrs[afterIdx] if afterIdx < len(_instrs) else None
            if (after and after.OpCodeID == self.OpCodes.JUMP_ABSOLUTE_A
                    and (after.Argument or 0) == loop.start):
                deadTo = after.Offset + (after.Size or 2)
            self.addDeadRegion(F.Offset, deadTo)
            return

    isEgMatchCall = (isinstance(cond, ASTCall)
                     and isinstance(cond.func, ASTName)
                     and cond.func.name == "__check_eg_match__")
    isExceptCompare = (isinstance(cond, ASTCompare)
                       and cond.op == ASTCompare.CompareOp.Exception)

    if (not self.inMatchPattern
            and not isExceptCompare and not isEgMatchCall
            and self.code.Current.OpCodeID in condJumpOpcodes
            and tryStartConditionalExpression(self, cond, rawJumpTarget)):
        return

    if (self.code.Current.OpCodeID in (self.OpCodes.JUMP_IF_FALSE_A, self.OpCodes.JUMP_IF_TRUE_A)
            and self.code.Next is not None
            and self.code.Next.OpCodeID == self.OpCodes.POP_TOP):
        self.code.GoNext()

    cond_name = type(cond).__name__ if cond is not None else None
    debug_log(f"\nConditional jump at offset {self.code.Current.Offset}: curBlock={self.curBlock.type_str} (type={self.curBlock.blockType}), size={self.curBlock.size}, inited={self.curBlock.inited}")
    if self.curBlock.size > 0:
        debug_log(f"  Block nodes: {[type(n).__name__ for n in self.curBlock.nodes]}")

    if isExceptCompare or isEgMatchCall:
        if isExceptCompare:
            matchType = cond.right
        else:
            matchType = cond.pparams[1] if (getattr(cond, 'pparams', None) and len(cond.pparams) > 1) else None
        mt_name = type(matchType).__name__ if matchType is not None else None
        mt_frag = matchType.codeFragment() if (matchType is not None and callable(getattr(matchType, 'codeFragment', None))) else None
        debug_log(f"  EXCEPTION MATCH detected: Creating Except block with condition={mt_name} {mt_frag}")

        handlerEnd = self.findExceptionHandlerEnd(self.code.Current.Offset) if callable(getattr(self, 'findExceptionHandlerEnd', None)) else None
        if (self.curBlock.blockType == ASTBlock.BlockType.Except
                and self.curBlock.condition is None):
            self.curBlock.condition = matchType
            if handlerEnd:
                self.curBlock.end = handlerEnd
            self.curBlock.init()
            return
        else:
            end = handlerEnd or offs
            ifblk = ASTCondBlock(ASTBlock.BlockType.Except, self.code.Current.Offset, end, matchType, False)
            self.inExceptionTableHandler = True
    elif self.curBlock.blockType == ASTBlock.BlockType.Else:
        debug_log(f"  Checking ELIF conditions: size={self.curBlock.size}, blockType={self.curBlock.blockType}")
        if self.curBlock.size == 1:
            debug_log(f"    First node: {type(self.curBlock.nodes[0]).__name__}, blockType={self.curBlock.nodes[0].blockType}")

        elseHolder = self.blocks[len(self.blocks) - 2] if len(self.blocks) >= 2 else None
        priorSibling = (elseHolder.nodes[elseHolder.size - 1]
                        if (elseHolder is not None and elseHolder.size > 0)
                        else None)
        elseAttachesToIf = (isinstance(priorSibling, ASTCondBlock)
                            and (priorSibling.blockType == ASTBlock.BlockType.If
                                 or priorSibling.blockType == ASTBlock.BlockType.Elif))

        if (elseAttachesToIf
                and (self.curBlock.size == 0
                     or (self.curBlock.size == 1
                         and isinstance(self.curBlock.nodes[0], ASTCondBlock)
                         and self.curBlock.nodes[0].blockType == ASTBlock.BlockType.If))):
            # Collapse into elif statement
            debug_log(f"ELIF DETECTED: else block size={self.curBlock.size}, converting to elif at offset {self.code.Current.Offset}")
            startOffset = self.curBlock.start

            if self.curBlock.size == 1:
                self.curBlock.nodes.pop()

            self.blocks.pop()
            ifblk = ASTCondBlock(ASTBlock.BlockType.Elif, startOffset, offs, cond, neg)
    elif (self.curBlock.blockType == ASTBlock.BlockType.Else
          and self.curBlock.size > 0):
        # Else block not empty - elif not possible
        debug_log(f"ELIF NOT CREATED: else block size={self.curBlock.size} (not 0) at offset {self.code.Current.Offset}, nodes: {[type(n).__name__ for n in self.curBlock.nodes]}")

    if (self.curBlock.size == 0 and not self.curBlock.inited
            and self.curBlock.blockType == ASTBlock.BlockType.While
            and self.code.Current.LineNo == self.curBlock.line):
        # The condition for a while loop
        top = self.blocks.top()
        top.condition = cond
        top.negative = neg
        # Remember this header jump's raw target so a following header jump can
        # classify the fold: previous jump to the exit => AND, to the body => OR.
        top._condJumpRawTarget = rawJumpTarget
        if popped:
            top.init(popped)

        cond_frag = cond.codeFragment() if (cond is not None and callable(getattr(cond, 'codeFragment', None))) else cond
        debug_log(f"[processJumpOps] Set while condition at offset {self.code.Current.Offset}: {cond_name} = {cond_frag}")
        consumeChainedCompareEpilogue(self, top)
        return
    elif (self.curBlock.size == 0 and self.curBlock.end <= offs
          and self.curBlock.blockType in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif, ASTBlock.BlockType.While)):
        top = self.curBlock
        cond1 = top.condition
        self.blocks.pop()

        if (top.blockType == ASTBlock.BlockType.While
                and getattr(top, '_guardExitRaw', None) is not None
                and getattr(top, '_condJumpRawTarget', None) is not None
                and rawJumpTarget > self.code.Current.Offset):
            # While header fold with explicit jump-target geometry: the previous
            # header jump either short-circuits to the loop exit (AND: falsy lhs
            # skips the loop) or into the body (OR: truthy lhs enters the loop).
            lhs = cond1
            prevToExit = top._condJumpRawTarget == top._guardExitRaw
            wantNegated = top.negative if prevToExit else (not top.negative)
            if wantNegated:
                lhs = ASTUnary(cond1, ASTUnary.UnaryOp.Not)
                lhs.line = self.code.Current.LineNo
            newcond = ASTBinary(lhs, cond,
                                ASTBinary.BinOp.LogicalAnd if prevToExit else ASTBinary.BinOp.LogicalOr)
            newcond.line = self.code.Current.LineNo
            ifblk = ASTCondBlock(top.blockType, top.start, top.end, newcond, neg)
            ifblk.line = top.line
            ifblk._guardExitRaw = top._guardExitRaw
            ifblk._condJumpRawTarget = rawJumpTarget
        else:
            nxt = self.code.Next
            if (self.curBlock.end == offs
                    or (nxt is not None and self.curBlock.end == nxt.Offset and not top.negative)):
                # if blah and blah
                newcond = ASTBinary(cond1, cond, ASTBinary.BinOp.LogicalAnd)
            else:
                # if <condition 1> or <condition 2>
                newcond = ASTBinary(cond1, cond, ASTBinary.BinOp.LogicalOr)
            newcond.line = self.code.Current.LineNo
            ifblk = ASTCondBlock(top.blockType, top.start, offs, newcond, neg)
    elif (self.curBlock.blockType == ASTBlock.BlockType.For
          and self.curBlock.comprehension
          and self.object.Reader.versionCompare(2, 7) >= 0):
        # Comprehension condition
        actualCond = cond
        if neg:
            actualCond = ASTUnary(cond, ASTUnary.UnaryOp.Not)
            actualCond.line = self.code.Current.LineNo
        self.curBlock.condition = actualCond
        return

    if not ifblk:
        shouldBeElif = False

        if len(self.blocks) > 0:
            parent = self.blocks.top()
            if parent.size > 0:
                lastNode = parent.nodes[parent.size - 1]

                lastNodeInStack = False
                for i in range(len(self.blocks)):
                    if self.blocks[i] is lastNode:
                        lastNodeInStack = True
                        break

                if (isinstance(lastNode, ASTCondBlock)
                        and (lastNode.blockType == ASTBlock.BlockType.If
                             or lastNode.blockType == ASTBlock.BlockType.Elif)
                        and not lastNodeInStack):

                    priorIsAssertGuard = (
                        lastNode.negative
                        and len(lastNode.nodes) == 1
                        and isinstance(lastNode.nodes[0], ASTRaise)
                    )

                    # A real elif/else requires the prior if's body NOT to fall
                    # through into this test: control must leave via a forward
                    # jump to the merge or a terminator (return/raise). Two
                    # independent consecutive ifs fall through, and rendering the
                    # second as elif changes semantics (`if a: x=1` + `if b: y=1`
                    # -> wrong `if a / elif b`). When the prior body terminates,
                    # `if` and `elif` compile identically, so elif stays valid.
                    # Only suppress on a positively-detected fall-through.
                    terminatorOps = set(v for v in [
                        self.OpCodes.RETURN_VALUE, self.OpCodes.RETURN_VALUE_A,
                        self.OpCodes.RETURN_CONST_A, self.OpCodes.RAISE_VARARGS_A,
                        self.OpCodes.RERAISE, self.OpCodes.RERAISE_A,
                        self.OpCodes.JUMP_FORWARD_A, self.OpCodes.JUMP_ABSOLUTE_A,
                        self.OpCodes.JUMP_BACKWARD_A, self.OpCodes.JUMP_BACKWARD_NO_INTERRUPT_A,
                    ] if v is not None)
                    priorFallsThrough = False
                    if lastNode.end > 0:
                        instrs = self.code.Instructions or []
                        lastBodyInstr = None
                        for i in range(len(instrs) - 1, -1, -1):
                            if instrs[i] and instrs[i].Offset < lastNode.end:
                                lastBodyInstr = instrs[i]
                                break
                        if lastBodyInstr is not None and lastBodyInstr.OpCodeID not in terminatorOps:
                            priorFallsThrough = True

                    if not priorIsAssertGuard and not priorFallsThrough:
                        shouldBeElif = True

                        debug_log(f"ELIF DETECTED: Creating elif at offset {self.code.Current.Offset} (follows {lastNode.type_str} at {lastNode.start})")

        if shouldBeElif:
            ifblk = ASTCondBlock(ASTBlock.BlockType.Elif, self.code.Current.Offset, offs, cond, neg)
        else:
            ifblk = ASTCondBlock(ASTBlock.BlockType.If, self.code.Current.Offset, offs, cond, neg)
        ifblk.line = self.code.Current.LineNo

    if ifblk:
        if popped:
            ifblk.init(popped)

        self.blocks.append(ifblk)
        self.curBlock = self.blocks.top()

        consumeChainedCompareEpilogue(self, ifblk)


# Chained comparison in a conditional (`if a < x < b:`). The condition is
# reconstructed correctly (a nested ASTCompare — the value-share prefix
# DUP_TOP+ROT_THREE (<=3.10) / SWAP 2+COPY 2 (3.11+) is treated as a no-op that
# folds the chain), but between the chain's final short-circuit jump and the
# real body the compiler emits a cleanup epilogue:
#
#     POP_JUMP_IF_FALSE/TRUE  <end>     <- creates this if-block (current instr)
#     JUMP_FORWARD            <body>    <- all-compares-true path
#     POP_TOP                           <- pop the duplicated middle value
#     [JUMP_FORWARD           <end>]    <- skip-body (absent when body terminates)
#   body: ...
#
# Without consuming it the JUMP_FORWARD/POP_TOP leak in as the if-body and the
# real body is hoisted out. Gated on the nested-ASTCompare chain signature.
def consumeChainedCompareEpilogue(self, ifblk):
    reader = getattr(self.object, "Reader", None)
    if reader is None:
        return
    if ifblk.blockType not in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif,
                               ASTBlock.BlockType.While):
        return
    cond = ifblk.condition
    if not isinstance(cond, ASTCompare) or not isinstance(cond.left, ASTCompare):
        return

    instructions = self.code.Instructions or []
    curIdx = self.code.CurrentInstructionIndex
    # 3.11+ wedges CACHE after the pop-jump; 3.14 also inserts NOT_TAKEN markers
    # before/after the JUMP_FORWARD. Skip both (pure no-ops) when scanning.
    noise = set(v for v in [self.OpCodes.CACHE, self.OpCodes.NOT_TAKEN,
                            self.OpCodes.INSTRUMENTED_NOT_TAKEN_A] if v is not None)

    def skipNoise(startIdx):
        i = startIdx
        while i < len(instructions) and instructions[i] is not None and instructions[i].OpCodeID in noise:
            i += 1
        return i if i < len(instructions) else -1

    def isPopTop(ins):
        return ins is not None and ins.OpCodeID in (self.OpCodes.POP_TOP, self.OpCodes.POP_TOP_A)

    jfIdx = skipNoise(curIdx + 1)
    jf = instructions[jfIdx] if jfIdx >= 0 else None
    popIdx = skipNoise(jfIdx + 1) if jfIdx >= 0 else -1
    popTop = instructions[popIdx] if popIdx >= 0 else None

    if jf is not None and jf.OpCodeID == self.OpCodes.JUMP_FORWARD_A and isPopTop(popTop):
        # Falls-through body shape: `<final jump>; JUMP_FORWARD <body>; POP_TOP`.
        # JUMP_FORWARD target = next-instruction offset + arg (x2 on 3.10+ per
        # BPO-27129). JumpTarget omits the doubling, so compute it here.
        jfArg = jf.Argument or 0
        if reader.versionCompare(3, 10) >= 0:
            jfArg *= 2
        bodyOffset = jf.Offset + (jf.Size or 2) + jfArg
        bodyIdx = -1
        for idx, ins in enumerate(instructions):
            if ins is not None and ins.Offset == bodyOffset:
                bodyIdx = idx
                break
        if bodyIdx <= curIdx:
            return
        # Leave Current just before the body so the main loop's GoNext lands on
        # it; the epilogue (JUMP_FORWARD/POP_TOP/[JUMP_FORWARD]) is skipped.
        self.code.GoNext(bodyIdx - 1 - curIdx)
        return

    # Inline-terminator body shape (`if not a<x<b: raise` / `... return`): the
    # body starts right after the final jump with no JUMP_FORWARD, and on
    # 3.10-3.12 the compiler duplicates the block tail at the first compare's
    # short-circuit target (chainSkipTarget = a POP_TOP + a copy of the body).
    # That region is dead in the reconstructed source; record it so the main
    # loop skips it once the inline body closes this block.
    dead = getattr(self, "chainSkipTarget", None)
    if isinstance(dead, int) and self.code.Current.Offset < dead < ifblk.end:
        deadInstr = next((i for i in instructions if i is not None and i.Offset == dead), None)
        if isPopTop(deadInstr):
            if not hasattr(self, "chainDeadRegions") or self.chainDeadRegions is None:
                self.chainDeadRegions = []
            self.chainDeadRegions.append({'from': dead, 'to': ifblk.end})
    self.chainSkipTarget = None


def handleJumpAbsoluteA(self):
    if self.skipNextJump:
        self.skipNextJump = False
        return

    while (self.curBlock.end > 0
           and self.curBlock.end <= self.code.Current.Offset
           and self.curBlock.blockType != ASTBlock.BlockType.Main
           and len(self.blocks) > 1):

        debug_log(f"[handleJumpAbsolute] Closing ended block {self.curBlock.type_str}({self.curBlock.start}-{self.curBlock.end}) at offset {self.code.Current.Offset}")

        closedBlock = self.blocks.pop()
        self.curBlock = self.blocks.top()
        self.curBlock.append(closedBlock)

        debug_log(f"  -> Appended to {self.curBlock.type_str}({self.curBlock.start}-{self.curBlock.end}), now has {len(self.curBlock.nodes)} nodes")

    offs = self.code.Current.Argument
    if self.object.Reader.versionCompare(3, 10) >= 0:
        offs *= 2  # 2 bytes size - BPO-27129

    # 3.8-3.10 `continue`: an unconditional JUMP_ABSOLUTE back to the loop top
    # from inside a conditional in the loop body. Require an EMPTY conditional
    # body (`if c: continue` reaches this jump with the If still empty).
    if (self.object.Reader.versionCompare(3, 8) >= 0
            and self.curBlock.size == 0
            and self.curBlock.blockType in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif, ASTBlock.BlockType.Else)
            and not self.hasTerminatingKeyword(self.curBlock)):
        loop = None
        for bi in range(len(self.blocks) - 1, -1, -1):
            b = self.blocks[bi]
            if b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor):
                loop = b
                break
        if loop:
            isContinue = offs < loop.start
            if (not isContinue and offs == loop.start and callable(getattr(self, 'getBackJumpMap', None))):
                farthest = self.getBackJumpMap().get(offs)
                isContinue = bool(farthest and farthest['offset'] > self.code.Current.Offset)
            if isContinue:
                condTest = set(v for v in [
                    self.OpCodes.POP_JUMP_IF_FALSE_A, self.OpCodes.POP_JUMP_IF_TRUE_A,
                    self.OpCodes.POP_JUMP_FORWARD_IF_FALSE_A, self.OpCodes.POP_JUMP_FORWARD_IF_TRUE_A,
                    self.OpCodes.POP_JUMP_IF_NONE_A, self.OpCodes.POP_JUMP_IF_NOT_NONE_A,
                    self.OpCodes.JUMP_IF_FALSE_A, self.OpCodes.JUMP_IF_TRUE_A,
                    self.OpCodes.JUMP_IF_FALSE_OR_POP_A, self.OpCodes.JUMP_IF_TRUE_OR_POP_A,
                ] if v is not None)
                sideEffect = set(v for v in [
                    self.OpCodes.STORE_FAST_A, self.OpCodes.STORE_NAME_A, self.OpCodes.STORE_GLOBAL_A,
                    self.OpCodes.STORE_DEREF_A, self.OpCodes.STORE_ATTR_A, self.OpCodes.STORE_ATTR,
                    self.OpCodes.STORE_SUBSCR, self.OpCodes.STORE_SUBSCR_A, self.OpCodes.DELETE_FAST_A,
                    self.OpCodes.DELETE_NAME_A, self.OpCodes.DELETE_GLOBAL_A, self.OpCodes.RETURN_VALUE,
                    self.OpCodes.RETURN_VALUE_A, self.OpCodes.RETURN_CONST_A, self.OpCodes.RAISE_VARARGS_A,
                    self.OpCodes.IMPORT_NAME_A, self.OpCodes.YIELD_VALUE, self.OpCodes.YIELD_VALUE_A,
                    self.OpCodes.SETUP_FINALLY_A, self.OpCodes.SETUP_WITH_A, self.OpCodes.FOR_ITER_A,
                    self.OpCodes.POP_TOP, self.OpCodes.POP_TOP_A,
                ] if v is not None)
                insList = self.code.Instructions or []
                fi = self.code.GetIndexByOffset(self.curBlock.end)
                steps = 0
                while fi >= 0 and fi < len(insList) and steps < 16:
                    ins = insList[fi]
                    if not ins:
                        break
                    if ins.OpCodeID in condTest:
                        keepContinue = False
                        if (self.object.Reader.versionCompare(3, 11) < 0
                                and ins.OpCodeID in (self.OpCodes.POP_JUMP_IF_FALSE_A, self.OpCodes.POP_JUMP_IF_TRUE_A)):
                            t = ins.Argument or 0
                            if self.object.Reader.versionCompare(3, 10) >= 0:
                                t *= 2
                            nxt2 = insList[fi + 1] if fi + 1 < len(insList) else None
                            if t < ins.Offset and nxt2 and nxt2.OpCodeID == self.OpCodes.JUMP_ABSOLUTE_A:
                                a = nxt2.Argument or 0
                                if self.object.Reader.versionCompare(3, 10) >= 0:
                                    a *= 2
                                if a > nxt2.Offset:
                                    keepContinue = True  # bottom test -> keep continue
                        if keepContinue:
                            break
                        isContinue = False
                        break
                    if ins.OpCodeID in sideEffect:
                        break  # real body -> keep continue
                    fi += 1
                    steps += 1
            if isContinue:
                self.curBlock.append(ASTKeyword(ASTKeyword.Word.Continue))
                return

    # 3.8/3.9 `break`: an unconditional JUMP_ABSOLUTE from inside the loop to
    # (or past) the loop's end. Mirrors the 3.11+ JUMP_FORWARD break branch.
    if (self.object.Reader.versionCompare(3, 8) >= 0
            and self.object.Reader.versionCompare(3, 10) < 0):
        loop = None
        for bi in range(len(self.blocks) - 1, -1, -1):
            b = self.blocks[bi]
            if b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor):
                loop = b
                break
        if loop and loop.end > 0 and self.code.Current.Offset < loop.end and offs >= loop.end:
            if not self.hasTerminatingKeyword(self.curBlock):
                self.curBlock.append(ASTKeyword(ASTKeyword.Word.Break))
            return

    if self.curBlock.blockType == ASTBlock.BlockType.Container:
        cont = self.curBlock
        nxt = self.code.Next
        cont_except = cont.except_
        if cont.hasExcept and nxt is not None and nxt.Offset <= cont_except:
            handlerEnd = cont_except
            cursor = cont_except
            for i in range(200):
                instr = self.code.PeekInstructionAtOffset(cursor)
                if not instr:
                    break
                if instr.OpCodeID == self.OpCodes.END_FINALLY:
                    handlerEnd = instr.Offset
                    break
                cursor = instr.Offset + (instr.Size or 3)
            cont.end = handlerEnd
            except_blk = ASTCondBlock(ASTBlock.BlockType.Except, self.code.Current.Offset, handlerEnd, None, False)
            except_blk.init()
            self.blocks.append(except_blk)
            self.curBlock = self.blocks.top()
            return

    nxt = self.code.Next
    if nxt is not None and offs <= nxt.Offset:
        if self.curBlock.blockType == ASTBlock.BlockType.For:
            is_jump_to_start = offs == self.curBlock.start
            should_pop_for_block = self.curBlock.comprehension
            should_add_for_block = (self.object.Reader.versionCompare(3, 8) >= 0
                                    and is_jump_to_start and not self.curBlock.comprehension)

            if should_pop_for_block or should_add_for_block:
                top = self.dataStack.top()

                from depyo.ast_node import ASTComprehension
                if isinstance(top, ASTComprehension):
                    top.addGenerator(self.curBlock)
                    self.blocks.pop()
                    self.curBlock = self.blocks.top()
                    if not (self.curBlock.blockType == ASTBlock.BlockType.For and self.curBlock.comprehension):
                        isBareStatement = top.kind == ASTComprehension.GENERATOR
                        if not isBareStatement and callable(getattr(self.code, 'PeekInstructionAtOffset', None)):
                            nxt2 = self.code.Next
                            scanOff = nxt2.Offset if nxt2 is not None else None
                            SKIP_OPS = [
                                self.OpCodes.DELETE_FAST_A,
                                self.OpCodes.DELETE_NAME_A,
                                self.OpCodes.DELETE_GLOBAL_A,
                                self.OpCodes.DELETE_DEREF_A,
                                self.OpCodes.JUMP_ABSOLUTE_A,
                                self.OpCodes.JUMP_FORWARD_A,
                            ]
                            for i in range(12):
                                if scanOff is None:
                                    break
                                ins = self.code.PeekInstructionAtOffset(scanOff)
                                if not ins:
                                    break
                                if ins.OpCodeID in SKIP_OPS:
                                    scanOff = ins.Offset + (ins.Size or 3)
                                    continue
                                if ins.OpCodeID == self.OpCodes.POP_TOP:
                                    nextIns = self.code.PeekInstructionAtOffset(ins.Offset + (ins.Size or 1))
                                    if nextIns and nextIns.OpCodeID in SKIP_OPS:
                                        scanOff = ins.Offset + (ins.Size or 1)
                                        continue
                                    isBareStatement = True
                                break
                        if isBareStatement:
                            comp = self.dataStack.pop()
                            self.curBlock.append(comp)
                else:
                    tmp = self.curBlock
                    self.blocks.pop()
                    self.curBlock = self.blocks.top()
                    if (should_add_for_block
                            or (self.curBlock is self.blocks[0] and len(self.curBlock.nodes) == 0)):
                        self.curBlock.append(tmp)
        elif self.curBlock.blockType == ASTBlock.BlockType.Else:
            self.blocks.pop()
            self.blocks.top().append(self.curBlock)
            self.curBlock = self.blocks.top()

            if (self.curBlock.blockType == ASTBlock.BlockType.Container
                    and not self.curBlock.hasFinally):
                self.blocks.pop()
                self.blocks.top().append(self.curBlock)
                self.curBlock = self.blocks.top()
        elif (self.curBlock.blockType == ASTBlock.BlockType.Except
              and callable(getattr(self.code, 'PeekInstructionAtOffset', None))
              and (self.code.Prev is None or self.code.Prev.OpCodeID not in (self.OpCodes.JUMP_ABSOLUTE_A, self.OpCodes.JUMP_FORWARD_A))
              and len(self.blocks) >= 2
              and self.blocks[len(self.blocks) - 2].blockType == ASTBlock.BlockType.Container):
            endFinallyAhead = False
            nxt2 = self.code.Next
            scan = nxt2.Offset if nxt2 is not None else None
            for i in range(4):
                if scan is None:
                    break
                instr = self.code.PeekInstructionAtOffset(scan)
                if not instr:
                    break
                if instr.OpCodeID == self.OpCodes.END_FINALLY:
                    endFinallyAhead = True
                    scan = instr.Offset + (instr.Size or 1)
                    break
                if instr.OpCodeID != self.OpCodes.POP_TOP:
                    break
                scan = instr.Offset + (instr.Size or 1)

            if endFinallyAhead:
                elseEnd = scan
                cursor = scan
                hasBody = False
                for i in range(200):
                    instr = self.code.PeekInstructionAtOffset(cursor)
                    if not instr:
                        break
                    if (instr.OpCodeID == self.OpCodes.JUMP_ABSOLUTE_A
                            and instr.JumpTarget == self.code.Current.JumpTarget):
                        elseEnd = instr.Offset + (instr.Size or 3)
                        break
                    if instr.OpCodeID == self.OpCodes.POP_BLOCK:
                        elseEnd = instr.Offset
                        break
                    hasBody = True
                    cursor = instr.Offset + (instr.Size or 3)

                if not hasBody:
                    # No else body - fall through to default jump handling.
                    pass
                else:
                    except_blk = self.blocks.pop()
                    self.curBlock = self.blocks.top()
                    if not except_blk.empty():
                        self.curBlock.append(except_blk)
                    if self.curBlock.blockType == ASTBlock.BlockType.Container:
                        self.curBlock.end = elseEnd

                    elseblk = ASTBlock(ASTBlock.BlockType.Else, self.code.Current.Offset, elseEnd)
                    elseblk.init()
                    self.blocks.append(elseblk)
                    self.curBlock = self.blocks.top()
                    return
        else:
            loopBlock = None
            for blockIdx in range(len(self.blocks) - 1, 0, -1):
                if self.blocks[blockIdx].blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor):
                    loopBlock = self.blocks[blockIdx]
                    break

            if not loopBlock:
                if (offs == self.code.Current.Offset
                        and self.object.Reader.versionCompare(3, 8) >= 0):
                    whileBlk = ASTCondBlock(ASTBlock.BlockType.While, offs, offs, None, False)
                    whileBlk.init()
                    whileBlk.line = self.code.Current.LineNo
                    whileBlk.append(ASTKeyword(ASTKeyword.Word.Pass))
                    self.curBlock.append(whileBlk)
                return

            if loopBlock.start > offs:
                if loopBlock.end > self.code.Current.Offset:
                    debug_log(f"[handleJumpAbsolute] Correcting loop end: {loopBlock.type_str}({loopBlock.start}-{loopBlock.end}) -> end={self.code.Current.Offset} (jump to outer at {offs})")
                    loopBlock.end = self.code.Current.Offset

            nxt2 = self.code.Next
            if nxt2 is not None and self.curBlock.end == nxt2.Offset:
                return

            if self.code.Prev is not None and self.code.Prev.OpCodeID in (self.OpCodes.JUMP_ABSOLUTE_A, self.OpCodes.JUMP_FORWARD_A):
                return

            if self.hasTerminatingKeyword(self.curBlock):
                return

            if (self.curBlock.blockType in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif, ASTBlock.BlockType.Else)
                    and len(self.curBlock.nodes) == 0):
                self.curBlock.append(ASTKeyword(ASTKeyword.Word.Continue))
                return

            blockEnd = loopBlock.end
            instr = self.code.PeekInstructionAtOffset(blockEnd)
            if not instr:
                return
            currentIndex = instr.InstructionIndex

            while blockEnd > loopBlock.start:
                if (instr.OpCodeID == self.OpCodes.JUMP_ABSOLUTE_A
                        and (instr.JumpTarget == loopBlock.start + 3
                             or instr.JumpTarget < loopBlock.start)):
                    currentIndex -= 1
                    instr = self.code.PeekInstructionAt(currentIndex)
                    blockEnd = instr.Offset
                else:
                    return

            if self.code.Current.Offset < blockEnd:
                self.curBlock.append(ASTKeyword(ASTKeyword.Word.Continue))

        # We're in a loop, this jumps back to the start
        return

    if self.curBlock.blockType == ASTBlock.BlockType.Container:
        cont = self.curBlock
        # EXPERIMENT
        nxt3 = self.code.Next
        cont_except = cont.except_
        if cont.hasExcept and nxt3 is not None and nxt3.Offset <= cont_except:
            except_blk = ASTCondBlock(ASTBlock.BlockType.Except, self.code.Current.Offset, self.code.Current.JumpTarget, None, False)
            except_blk.init()
            self.blocks.append(except_blk)
            self.curBlock = self.blocks.top()
        return

    prev = self.curBlock

    if len(self.blocks) > 1:
        while True:
            self.blocks.pop()
            self.blocks.top().append(prev)

            if prev.blockType in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif):
                top = self.blocks.top()
                next_blk = ASTBlock(ASTBlock.BlockType.Else, self.code.Current.Offset, top.end)
                top.end = self.code.Current.Offset
                if prev.inited == ASTCondBlock.InitCondition.PrePopped:
                    next_blk.init(ASTCondBlock.InitCondition.PrePopped)

                debug_log(f"ELSE BLOCK CREATED at offset {self.code.Current.Offset}, end={next_blk.end}")

                self.blocks.append(next_blk)
                prev = None
            elif prev.blockType == ASTBlock.BlockType.Except:
                # After closing one handler we speculatively open a fresh
                # Except slot in case another handler follows. But if the
                # chain has no more user-written handlers — only CPython's
                # synthetic END_FINALLY re-raise terminator before our
                # jump target — pushing an empty Except here would render
                # as a phantom `except: pass`.
                chain_terminated = False
                target = self.code.Current.JumpTarget
                nxt_e = self.code.Next
                cursor_start = nxt_e.Offset if nxt_e is not None else None
                if target is not None and cursor_start is not None and cursor_start < target:
                    cursor = cursor_start
                    for _k in range(32):
                        if cursor >= target:
                            break
                        instr = self.code.PeekInstructionAtOffset(cursor)
                        if instr is None:
                            break
                        if instr.OpCodeID == self.OpCodes.END_FINALLY:
                            chain_terminated = True
                            break
                        cursor = instr.Offset + (getattr(instr, "Size", None) or 1)
                if chain_terminated:
                    prev = None
                else:
                    top = self.blocks.top()
                    next_blk = ASTCondBlock(ASTBlock.BlockType.Except, top.start, top.end, None, False)
                    next_blk.init()

                    self.blocks.append(next_blk)
                    prev = None
            elif prev.blockType == ASTBlock.BlockType.Else:
                # Special case
                if self.blocks.top().blockType != ASTBlock.BlockType.Main:
                    prev = self.blocks.top()
                else:
                    prev = None
            else:
                prev = None

            if prev is None:
                break

    self.curBlock = self.blocks.top()


def handleJumpForwardA(self):
    processJumpForward(self)


def handleInstrumentedJumpForwardA(self):
    processJumpForward(self)


def handleJumpA(self):
    # Python 3.13+ JUMP: treat as forward jump
    processJumpForward(self)


def handleJumpNoInterruptA(self):
    # Python 3.13+ JUMP_NO_INTERRUPT: same as JUMP for decompilation
    processJumpForward(self)


def processJumpForward(self):
    if self.skipNextJump:
        self.skipNextJump = False
        return

    # Capture true-branch value for conditional expression (ternary) rewrites.
    if captureTrueBranchForConditional(self):
        return

    # A forward jump out of the enclosing loop is a `break`. CPython 3.11+ keeps
    # breaks as explicit JUMP_FORWARDs to shared post-loop code (unlike 3.10/3.12
    # which often inline a trailing return); without this they collapse into a
    # spurious `else` or an empty `if ...: pass` that drops the loop exit. Older
    # versions still use SETUP_LOOP/BREAK_LOOP and are handled elsewhere.
    if self.object.Reader.versionCompare(3, 11) >= 0:
        boffs = self.code.Current.Argument
        if self.object.Reader.versionCompare(3, 10) >= 0:
            boffs *= 2
        nxt = self.code.Next
        target = (nxt.Offset if nxt is not None else 0) + boffs
        for bi in range(len(self.blocks) - 1, -1, -1):
            b = self.blocks[bi]
            if b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For,
                               ASTBlock.BlockType.AsyncFor):
                # b.end is the loop-back offset; a jump *to* it is normal loop
                # iteration (or a `continue`), only a jump *past* it (to post-loop
                # code) is a `break`. Use strict `>` so the try-success path that
                # targets the loop-back is not mistaken for a break.
                if b.end > 0 and self.code.Current.Offset < b.end and target > b.end:
                    if not self.hasTerminatingKeyword(self.curBlock):
                        self.curBlock.append(ASTKeyword(ASTKeyword.Word.Break))
                    return
                break  # only the innermost enclosing loop governs a break

    offs = self.code.Current.Argument
    if self.object.Reader.versionCompare(3, 10) >= 0:
        offs *= 2  # 2 bytes per offset as per BPO-27129

    if self.curBlock.blockType == ASTBlock.BlockType.Container:
        cont = self.curBlock
        if cont.hasExcept:
            nxt = self.code.Next
            self.curBlock.end = (nxt.Offset if nxt is not None else 0) + offs
            except_blk = ASTCondBlock(ASTBlock.BlockType.Except, self.code.Current.Offset, self.curBlock.end, None, False)
            except_blk.init()
            self.blocks.append(except_blk)
            self.curBlock = self.blocks.top()
        return

    prev = self.curBlock

    if len(self.blocks) > 1:
        while True:
            self.blocks.pop()

            if not self.blocks.empty():
                self.blocks.top().append(prev)

            if (prev.blockType == ASTBlock.BlockType.If
                    or prev.blockType == ASTBlock.BlockType.Elif):
                if offs < 3:
                    prev = None
                    if prev is None:
                        break
                    continue
                nxt = self.code.Next
                next_blk = ASTBlock(ASTBlock.BlockType.Else, self.code.Current.Offset, (nxt.Offset if nxt is not None else 0) + offs)
                if prev.inited == ASTCondBlock.InitCondition.PrePopped:
                    next_blk.init(ASTCondBlock.InitCondition.PrePopped)

                self.blocks.append(next_blk)
                prev = None
            elif prev.blockType == ASTBlock.BlockType.Except and offs > 2:
                if self.inExceptionGroup:
                    nxt = self.code.Next
                    jumpTarget = (nxt.Offset if nxt is not None else 0) + offs
                    hasNextEgMatch = False
                    scanOffset = nxt.Offset if nxt is not None else 0
                    for i in range(40):
                        if scanOffset > jumpTarget + 20:
                            break
                        instr = self.code.PeekInstructionAtOffset(scanOffset)
                        if not instr:
                            break
                        if instr.OpCodeID == self.OpCodes.CHECK_EG_MATCH:
                            hasNextEgMatch = True
                            break
                        if (instr.OpCodeID == self.OpCodes.CALL_INTRINSIC_2
                                or instr.OpCodeID == self.OpCodes.POP_EXCEPT
                                or instr.OpCodeID == self.OpCodes.RERAISE):
                            break
                        scanOffset += 2
                    if not hasNextEgMatch:
                        prev = None
                        break
                next_blk = None

                nxt = self.code.Next
                jumpTarget = (nxt.Offset if nxt is not None else 0) + offs
                nextIsElse = (nxt is not None and nxt.OpCodeID == self.OpCodes.END_FINALLY)
                if not nextIsElse and callable(getattr(self.code, 'PeekInstructionAtOffset', None)):
                    scan = nxt.Offset if nxt is not None else None
                    for i in range(4):
                        if scan is None or scan >= jumpTarget:
                            break
                        instr = self.code.PeekInstructionAtOffset(scan)
                        if not instr:
                            break
                        if instr.OpCodeID == self.OpCodes.END_FINALLY:
                            nextIsElse = True
                            break
                        if instr.OpCodeID != self.OpCodes.POP_TOP:
                            break
                        scan = instr.Offset + instr.Size

                if nextIsElse:
                    next_blk = ASTBlock(ASTBlock.BlockType.Else, self.code.Current.Offset, self.code.Current.JumpTarget)
                    next_blk.init()
                else:
                    next_blk = ASTCondBlock(ASTBlock.BlockType.Except, self.code.Current.Offset, (nxt.Offset if nxt is not None else 0) + offs, None, False)
                    next_blk.init()

                self.blocks.append(next_blk)
                prev = None
            elif prev.blockType == ASTBlock.BlockType.Else:
                prev = self.blocks.top()

                if prev.blockType == ASTBlock.BlockType.Main:
                    prev = None
            elif (prev.blockType == ASTBlock.BlockType.Try
                  and prev.end < (self.code.Next.Offset if self.code.Next is not None else 0) + offs):
                self.dataStack.pop()

                if self.blocks.top().blockType == ASTBlock.BlockType.Container:
                    cont = self.blocks.top()
                    if cont.hasExcept:
                        nxt = self.code.Next
                        except_blk = ASTCondBlock(ASTBlock.BlockType.Except, prev.end, (nxt.Offset if nxt is not None else 0) + offs, None, False)
                        except_blk.init()
                        self.blocks.append(except_blk)
                else:
                    debug_error("Something TERRIBLE happened!!\n")
                prev = None
            else:
                prev = None

            if prev is None:
                break

    self.curBlock = self.blocks.top()

    if self.curBlock.blockType == ASTBlock.BlockType.Except:
        nxt = self.code.Next
        self.curBlock.end = (nxt.Offset if nxt is not None else 0) + offs


def handleJumpBackwardA(self):
    # Python 3.11+ JUMP_BACKWARD: either a loop's own loop-back (structural; the
    # infinite/duplicated-condition while detectors dead-region-skip it, and a
    # for-loop's loop-back arrives with curBlock == the loop itself), or a
    # `continue` from inside a conditional in the loop body.
    debug_log(f"[JUMP_BACKWARD] at offset {self.code.Current.Offset}, target_delta={self.code.Current.Argument}")

    instrs = self.code.Instructions or []
    idx = self.code.CurrentInstructionIndex
    arg = (self.code.Current.Argument or 0) * 2  # 3.11+ wordcode (BPO-27129)
    j = idx + 1
    while j < len(instrs) and instrs[j] and instrs[j].OpCodeID == self.OpCodes.CACHE:
        j += 1
    base = (instrs[j].Offset if (j < len(instrs) and instrs[j])
            else (self.code.Current.Offset + (self.code.Current.Size or 2)))
    target = base - arg

    loop = None
    for bi in range(len(self.blocks) - 1, -1, -1):
        b = self.blocks[bi]
        if b.blockType in (ASTBlock.BlockType.While, ASTBlock.BlockType.For, ASTBlock.BlockType.AsyncFor):
            loop = b
            break
    if loop is None:
        return
    if self.curBlock.blockType not in (ASTBlock.BlockType.If, ASTBlock.BlockType.Elif, ASTBlock.BlockType.Else):
        return
    if self.hasTerminatingKeyword(self.curBlock):
        return

    # A back-edge from inside a body conditional is a `continue` when it is not
    # the loop's own re-entry: either it targets above the loop body start (a
    # duplicated-condition while re-tests at the top), or a STRICTLY LATER
    # back-edge lands on the same target — the later one is the real loop-back, so
    # this earlier jump skips the rest of the body. (loop.start can be reported at
    # the code top rather than the condition top, e.g. on 3.14, so the farthest-
    # back-edge test must not be gated on target === loop.start.)
    isContinue = target < loop.start
    if not isContinue and callable(getattr(self, 'getBackJumpMap', None)):
        farthest = self.getBackJumpMap().get(target)
        isContinue = bool(farthest and farthest['offset'] > self.code.Current.Offset)
    if isContinue:
        self.curBlock.append(ASTKeyword(ASTKeyword.Word.Continue))


def handleJumpBackwardNoInterruptA(self):
    # Python 3.11+ JUMP_BACKWARD_NO_INTERRUPT
    debug_log(f"[JUMP_BACKWARD_NO_INTERRUPT] at offset {self.code.Current.Offset}")
    # Same as JUMP_BACKWARD for decompiler purposes


# Python 3.11 conditional backward jumps (POP_JUMP_BACKWARD_IF_TRUE/FALSE).
# These are the loop-back re-test of a duplicated-condition `while`: when the
# while is reconstructed, the whole bottom copy sits in a chainDeadRegion and is
# skipped before dispatch, so this handler only runs for loop shapes we did NOT
# reconstruct (e.g. a chained comparison inside a `while`, tracked in #14).
# Pop the tested condition to keep the data stack balanced, then reuse
# JUMP_BACKWARD's continue detection.
def _conditionalJumpBackward(self):
    if len(self.dataStack) > 0:
        self.dataStack.pop()
    handleJumpBackwardA(self)


def handlePopJumpBackwardIfTrueA(self):
    _conditionalJumpBackward(self)


def handlePopJumpBackwardIfFalseA(self):
    _conditionalJumpBackward(self)


def handleJumpIfNotExcMatchA(self):
    # Use same logic as other conditional jumps; stack top is comparison result.
    processJumpOps(self)


def handleNotTaken(self):
    # Instrumentation hint (3.13+) used in instrumented builds; ignore for decompilation.
    debug_log(f"[NOT_TAKEN] at offset {self.code.Current.Offset}")


def handleInstrumentedNotTakenA(self):
    # Instrumentation marker for untaken branch; no stack effect.
    debug_log(f"[INSTRUMENTED_NOT_TAKEN] at offset {self.code.Current.Offset}")
