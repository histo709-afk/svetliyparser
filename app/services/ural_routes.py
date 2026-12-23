"""One-time archive for the 23 Dec 2026 Ural source inventory."""
from sqlalchemy import text, bindparam

DEST = -1004455437967

PERM = {
    347: 375, 352: 380, 367: 395, 370: 398, 372: 400, 374: 402, 375: 403, 376: 404, 388: 416,
    391: 419, 394: 422, 396: 424, 401: 429, 402: 430, 407: 435, 411: 439, 420: 448, 422: 450,
    431: 459, 435: 463, 438: 466, 446: 474, 452: 480, 456: 484, 463: 491, 474: 502, 480: 508,
    484: 512, 487: 515, 498: 526, 509: 537, 520: 548, 521: 549, 523: 551, 524: 552, 548: 576,
    552: 580, 554: 582, 557: 585, 565: 593, 567: 595, 568: 596, 572: 600, 593: 621, 597: 625,
    602: 630, 613: 641, 616: 644, 624: 652, 626: 654, 627: 655, 630: 658, 636: 664, 641: 669,
    657: 685, 662: 690, 668: 696, 669: 697, 674: 702, 675: 703, 680: 708, 695: 723, 696: 724,
    697: 725, 698: 726, 700: 728, 708: 736, 709: 737, 718: 746, 719: 747, 729: 757, 732: 760,
    737: 765, 746: 774, 753: 781, 754: 782, 756: 784, 760: 788, 767: 795, 769: 797, 777: 805,
    779: 807, 798: 826, 799: 827, 800: 828, 807: 835, 809: 837, 812: 840, 815: 843, 826: 854,
    827: 855, 835: 863, 838: 866, 841: 869, 842: 870, 858: 886, 863: 891, 864: 892, 871: 899,
    883: 911, 887: 915, 890: 918, 891: 919, 892: 920, 893: 921, 895: 923, 896: 924,
}

TYUMEN = {
    350: 378, 351: 379, 362: 390, 365: 393, 368: 396, 371: 399, 373: 401, 385: 413, 392: 420,
    406: 434, 413: 441, 414: 442, 415: 443, 416: 444, 419: 447, 424: 452, 437: 465, 442: 470,
    448: 476, 449: 477, 450: 478, 451: 479, 454: 482, 455: 483, 460: 488, 466: 494, 467: 495,
    468: 496, 475: 503, 476: 504, 478: 506, 486: 514, 488: 516, 490: 518, 492: 520, 496: 524,
    497: 525, 503: 531, 504: 532, 506: 534, 513: 541, 515: 543, 517: 545, 530: 558, 532: 560,
    535: 563, 538: 566, 543: 571, 545: 573, 546: 574, 547: 575, 555: 583, 558: 586, 559: 587,
    563: 591, 564: 592, 569: 597, 570: 598, 571: 599, 576: 604, 580: 608, 583: 611, 585: 613,
    588: 616, 589: 617, 590: 618, 594: 622, 595: 623, 598: 626, 603: 631, 604: 632, 606: 634,
    607: 635, 609: 637, 610: 638, 611: 639, 612: 640, 614: 642, 615: 643, 617: 645, 618: 646,
    623: 651, 625: 653, 629: 657, 639: 667, 644: 672, 646: 674, 648: 676, 649: 677, 655: 683,
    656: 684, 659: 687, 660: 688, 671: 699, 672: 700, 678: 706, 681: 709, 687: 715, 690: 718,
    699: 727, 704: 732, 707: 735, 711: 739, 720: 748, 724: 752, 725: 753, 728: 756, 738: 766,
    744: 772, 745: 773, 747: 775, 748: 776, 749: 777, 752: 780, 757: 785, 758: 786, 763: 791,
    764: 792, 768: 796, 772: 800, 773: 801, 776: 804, 781: 809, 784: 812, 787: 815, 793: 821,
    808: 836, 811: 839, 814: 842, 819: 847, 822: 850, 823: 851, 824: 852, 825: 853, 832: 860,
    834: 862, 836: 864, 840: 868, 845: 873, 846: 874, 850: 878, 851: 879, 869: 897, 872: 900,
    877: 905, 879: 907, 881: 909, 884: 912, 888: 916, 889: 917,
}

KURGAN = {
    353: 381, 360: 388, 378: 406, 384: 412, 410: 438, 417: 445, 432: 460, 436: 464, 469: 497,
    482: 510, 489: 517, 493: 521, 505: 533, 508: 536, 516: 544, 531: 559, 551: 579, 556: 584,
    560: 588, 562: 590, 566: 594, 619: 647, 664: 692, 665: 693, 685: 713, 689: 717, 726: 754,
    780: 808, 783: 811, 803: 831, 804: 832, 894: 922,
}

# Reviewed route id -> source id. Mixed-region channels stay in the Ural feed.
RETIRE = {**PERM, **TYUMEN, **KURGAN}
SNAPSHOT = text("""
    SELECT r.id, r.source_id, r.is_active, r.deleted_at
    FROM routes r JOIN destination_channels d ON r.destination_id=d.id
    WHERE d.telegram_id=:dest
""")


async def snapshot(conn):
    rows = await conn.execute(SNAPSHOT, {"dest": DEST})
    return {rid: (sid, bool(active), deleted) for rid, sid, active, deleted in rows}


async def archive(engine):
    async with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            await conn.execute(text("SET LOCAL lock_timeout='2s'"))
            await conn.execute(text("SET LOCAL statement_timeout='5s'"))
        before = await snapshot(conn)
        # Match the entire original cohort or change nothing. Later partial
        # manual restores must survive process restarts.
        if not all(before.get(rid) == (sid, True, None) for rid, sid in RETIRE.items()):
            return
        result = await conn.execute(text("""
            UPDATE routes SET is_active=false, deleted_at=CURRENT_TIMESTAMP
            WHERE destination_id=(SELECT id FROM destination_channels WHERE telegram_id=:dest)
              AND is_active AND deleted_at IS NULL AND id IN :ids
            RETURNING id, source_id
        """).bindparams(bindparam("ids", expanding=True)), {"dest": DEST, "ids": sorted(RETIRE)})
        if dict(result.all()) != RETIRE:
            raise RuntimeError("Ural routes changed during archive")
        after = await snapshot(conn)
        if any(after.get(i) != row for i, row in before.items() if i not in RETIRE):
            raise RuntimeError("Other Ural routes changed during archive")
    # Verify a fresh post-commit read without logging channel links or names.
    async with engine.connect() as conn:
        current = await snapshot(conn)
        pending = await conn.scalar(text("""
            SELECT count(*) FROM join_queue WHERE dest_telegram_id=:dest AND status='pending'
        """), {"dest": DEST})
        archived = [sum(i in current and current[i][0] == sid and not current[i][1]
                        and current[i][2] is not None for i, sid in group.items())
                    for group in (PERM, TYUMEN, KURGAN)]
        active = {i for i, (_, enabled, deleted) in current.items() if enabled and deleted is None}
        kept = sum(current.get(i) == row and i in active for i, row in before.items() if i not in RETIRE)
        print("URAL_ARCHIVED", "perm", archived[0], "tyumen", archived[1], "kurgan", archived[2],
              "remaining_target", len(active & RETIRE.keys()), "active", len(active),
              "unchanged_active", kept, "pending", pending, flush=True)
