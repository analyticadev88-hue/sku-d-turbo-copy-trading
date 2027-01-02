CREATE TABLE "AnalysisPair" (
    "id" TEXT NOT NULL,
    "slot" INTEGER NOT NULL,
    "symbol" TEXT NOT NULL,

    CONSTRAINT "AnalysisPair_pkey" PRIMARY KEY ("id")
);

CREATE UNIQUE INDEX "AnalysisPair_slot_key" ON "AnalysisPair"("slot");
