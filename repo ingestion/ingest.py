# pip install pandas
# pip install pydriller

# citing pydriller:
# @inproceedings{Spadini2018,
#   address = {New York, New York, USA},
#   author = {Spadini, Davide and Aniche, Maur\'{i}cio and Bacchelli, Alberto},
#   booktitle = {Proceedings of the 2018 26th ACM Joint Meeting on European Software Engineering Conference and Symposium on the Foundations of Software Engineering - ESEC/FSE 2018},
#   doi = {10.1145/3236024.3264598},
#   isbn = {9781450355735},
#   keywords = {2018,acm reference format,and alberto bacchelli,davide spadini,git,gitpython,maur\'{i}cio aniche,mining software repositories,pydriller,python},
#   pages = {908--911},
#   publisher = {ACM Press},
#   title = {{PyDriller: Python framework for mining software repositories}},
#   url = {http://dl.acm.org/citation.cfm?doid=3236024.3264598},
#   year = {2018}
# }

import datetime as dt
import pandas as pd
from pydriller import Repository

repo_url = "https://github.com/ishepard/pydriller.git"

def all_time():
    # time is not constrained between dates
    return None, None

def between(since: dt.datetime, to: dt.datetime | None = None):
    return since, to

qsince, qto = between(dt.datetime(2026, 9, 15, tzinfo=dt.timezone.utc), None)
# or: qsince, qto = all_time()
commit_data = []
modified_files = 0
PADDINGTEXT, PADDINGCOUNT = "=", 60*2 # should be an even number as we will be splitting it.

print("Starting Git data ingestion...")
print(f"Finding commits within datetime range: since:{qsince} to:{qto}")

# 3. Ingest and traverse commits
# PyDriller automatically manages cloning and cleanup for remote URLs
for commit in Repository('https://github.com/ishepard/pydriller', since=qsince, to=qto).traverse_commits():
    
    date_string = commit.committer_date.strftime("%Y-%M-%D %H:%M:%S")
    header = "Commit@"+date_string
    headerpaddingcount = max(0, PADDINGCOUNT-len(header)) # the amount of PADDINGTEXTS that remain after header replaces
    print((PADDINGTEXT*(headerpaddingcount//2))+header+(PADDINGTEXT*(headerpaddingcount//2))) # centered
    print("msg.splitlines()[0] (first line of msg):")
    print(commit.msg.splitlines()[0])
    print(PADDINGTEXT*PADDINGCOUNT)
    print("modifiedfiles:")
    for f in commit.modified_files:
        print(f.filename, "has changed")
        # commit_data.append({
        #     "filename": f.filename,
        #     "change_type": f.change_type.name,
        #     "added_lines": f.added_lines,
        #     "deleted_lines": f.deleted_lines,
        # })
        modified_files += 1
    if modified_files==0 : print("No changed files.")
    print(PADDINGTEXT*PADDINGCOUNT)
    print()
    print()


    commit_data.append({
        "hash": commit.hash,
        "author": commit.author.name,
        "committer_date": commit.committer_date,
        "message": commit.msg,
    })

df = pd.DataFrame(commit_data)
df.to_csv("github_ingested_data.csv", index=False)

print(f"Ingestion complete! Ingested {(modified_files)} file-level modifications.")