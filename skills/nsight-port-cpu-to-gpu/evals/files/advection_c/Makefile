# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.

CC     := gcc
CFLAGS := -O2 -std=c99
LDLIBS := -lm

EXEC := advection_code

.PHONY: all run clean

all: $(EXEC)

$(EXEC): advection_code.c
	$(CC) $(CFLAGS) $< -o $@ $(LDLIBS)

run: $(EXEC)
	./$(EXEC)

clean:
	rm -f *.o $(EXEC)
