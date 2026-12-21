# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.

CXX      := g++
CXXFLAGS := -O2 -std=c++17

EXEC := advection_code

.PHONY: all run clean

all: $(EXEC)

$(EXEC): advection_code.cpp
	$(CXX) $(CXXFLAGS) $< -o $@

run: $(EXEC)
	./$(EXEC)

clean:
	rm -f *.o $(EXEC)
