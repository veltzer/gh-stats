"use strict";

// Ascending is the natural first direction for text columns and the rank;
// every other column starts with the largest value.
const ASCENDING_FIRST = new Set(["rank", "login", "location", "company"]);
const NUMBER = new Intl.NumberFormat("en");

const state = { users: [], key: "rank", ascending: true, filter: "" };

// ?user=<login> in the address marks that user's row, so a link from a
// user's own site can point at their place in the table.
const MARKED = new URLSearchParams(location.search).get("user")?.toLowerCase() ?? "";

function cell(row, text, className, title) {
    const td = document.createElement("td");
    td.textContent = text;
    if (className) {
        td.className = className;
    }
    if (title) {
        td.title = title;
    }
    row.append(td);
}

// A user GitHub would not count on some days has at least these counts.
function count(row, user, value) {
    if (user.missing_days) {
        const days = user.missing_days === 1 ? "1 day" : `${user.missing_days} days`;
        cell(row, `≥ ${NUMBER.format(value)}`, "num", `GitHub would not count ${days} of this user's activity`);
    } else {
        cell(row, NUMBER.format(value), "num");
    }
}

function sub(parent, text, className) {
    const span = document.createElement("span");
    span.className = className;
    span.textContent = text;
    parent.append(span);
}

function userCell(row, user) {
    const td = document.createElement("td");
    const box = document.createElement("div");
    box.className = "user";
    const img = document.createElement("img");
    img.src = `${user.avatar}${user.avatar.includes("?") ? "&" : "?"}s=64`;
    img.alt = "";
    img.loading = "lazy";
    const text = document.createElement("div");
    const link = document.createElement("a");
    link.href = `https://github.com/${user.login}`;
    link.textContent = user.login;
    text.append(link);
    if (user.name) {
        sub(text, user.name, "sub");
    }
    // Shown only where the Location and Company columns do not fit.
    for (const value of [user.location, user.company]) {
        if (value) {
            sub(text, value, "sub folded");
        }
    }
    box.append(img, text);
    td.append(box);
    row.append(td);
}

function compare(a, b) {
    const x = a[state.key];
    const y = b[state.key];
    let order = 0;
    if (typeof x === "number") {
        order = x - y;
    } else {
        // Users with nothing in a text column sort last either way.
        if (!x || !y) {
            return (x ? 0 : 1) - (y ? 0 : 1);
        }
        order = x.localeCompare(y, undefined, { sensitivity: "base" });
    }
    return state.ascending ? order : -order;
}

function render() {
    const needle = state.filter.toLowerCase();
    const shown = needle
        ? state.users.filter((user) => user.haystack.includes(needle))
        : state.users.slice();
    shown.sort(compare);
    const body = document.createDocumentFragment();
    for (const user of shown) {
        const row = document.createElement("tr");
        if (user.login.toLowerCase() === MARKED) {
            row.className = "marked";
        }
        cell(row, NUMBER.format(user.rank), "num");
        userCell(row, user);
        cell(row, user.location ?? "");
        cell(row, user.company ?? "");
        cell(row, NUMBER.format(user.followers), "num");
        count(row, user, user.public);
        count(row, user, user.private);
        body.append(row);
    }
    document.getElementById("rows").replaceChildren(body);
    for (const button of document.querySelectorAll("th button")) {
        if (button.dataset.key === state.key) {
            button.setAttribute("aria-sort", state.ascending ? "ascending" : "descending");
        } else {
            button.removeAttribute("aria-sort");
        }
    }
}

function day(iso) {
    return iso.slice(0, 10);
}

// data/<key>.top.json holds the first users of the ranking (scripts/top.py);
// the file of all of them is megabytes and is not loaded.
async function load(key) {
    const response = await fetch(`data/${key}.top.json`);
    if (!response.ok) {
        throw new Error(`data/${key}.top.json: HTTP ${response.status}`);
    }
    const data = await response.json();
    state.users = data.users.map((user, index) => ({
        ...user,
        rank: index + 1,
        haystack: [user.login, user.name, user.location, user.company].filter(Boolean).join(" ").toLowerCase(),
    }));
    document.title = `GitHub users in ${data.name} by public contributions`;
    document.getElementById("terms").textContent = data.terms.map((term) => `“${term}”`).join(", ");
    const period = data.period ? `, contributions from ${day(data.period.from)} to ${day(data.period.to)}` : "";
    const partial = data.limit === null ? "" : ` (a trial run, stopped at ${data.limit} users)`;
    document.getElementById("summary").textContent =
        `The first ${NUMBER.format(data.users.length)} of ${NUMBER.format(data.total)} users${period}, collected ${day(data.generated)}${partial}.`;
    render();
    document.querySelector("tr.marked")?.scrollIntoView({ block: "center" });
}

async function main() {
    const response = await fetch("data/index.json");
    if (!response.ok) {
        throw new Error(`data/index.json: HTTP ${response.status}`);
    }
    const countries = await response.json();
    const select = document.getElementById("country");
    for (const country of countries) {
        select.append(new Option(country.name, country.key));
    }
    const wanted = location.hash.slice(1);
    if (countries.some((country) => country.key === wanted)) {
        select.value = wanted;
    }
    select.addEventListener("change", () => {
        location.hash = select.value;
        load(select.value).catch(fail);
    });
    for (const button of document.querySelectorAll("th button")) {
        button.addEventListener("click", () => {
            const key = button.dataset.key;
            state.ascending = key === state.key ? !state.ascending : ASCENDING_FIRST.has(key);
            state.key = key;
            render();
        });
    }
    document.getElementById("filter").addEventListener("input", (event) => {
        state.filter = event.target.value;
        render();
    });
    await load(select.value);
}

function fail(error) {
    document.getElementById("summary").textContent = `Could not load the data: ${error.message}`;
}

main().catch(fail);
