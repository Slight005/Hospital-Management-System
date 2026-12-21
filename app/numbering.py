def next_doc_no(cur, name):
    """Return the next unique document number, e.g. 'RCP-000123'.

    Must be called inside a transaction() block. The row lock stops two
    people getting the same number at the same time.
    """
    cur.execute(
        "SELECT prefix, next_number, padding FROM doc_sequences WHERE name = %s FOR UPDATE",
        (name,),
    )
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"Unknown document sequence: {name}")
    cur.execute(
        "UPDATE doc_sequences SET next_number = next_number + 1 WHERE name = %s", (name,)
    )
    return f"{row['prefix']}{row['next_number']:0{row['padding']}d}"
