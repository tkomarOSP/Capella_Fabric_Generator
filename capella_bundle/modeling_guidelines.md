# Bringing SysML v1 Models and Boundary Diagrams into Capella: Starter Guidelines

**These guidelines are a starting point.** They haven't been tested on many conversions yet. If the engineer's team has its own version, for example in a shared guidelines notebook, follow that one instead. If not, suggest copying these somewhere the team can change them to fit how it models.

## Which layer to build in

| Source | Default | Change it when |
|---|---|---|
| SysML v1 model | **Logical Architecture** | Physical aspects are apparent: networks or buses, hardware types, connectors and wiring, software deployed on hardware. Then use the Physical Architecture, or both. |
| Boundary diagram | **Physical Architecture** | The blocks are clearly functions or roles rather than parts. |

A boundary diagram leans physical because of its link to the P-diagram. Part-to-part variation is a property of physical parts, and DFMEA and APQP build on it.

When you use both layers, keep behavior in the logical components and hardware in the physical nodes.

## How things map

| In the source | In Capella |
|---|---|
| Block or part that does something | Component. At the physical layer, a behavior component |
| Hardware part | Physical node |
| Something outside the system boundary | Actor |
| Activity or operation | Function, allocated to its component |
| Port | Port on the matching element, with the same name and direction |
| Connector that carries data, energy or material between behaviors | Component exchange |
| Connector that is a cable, pipe or mounting | Physical link between nodes |
| Connector from a block's own port to a part inside it | Delegation |
| Item flow | Functional exchange with a real exchange item allocated to it, not just a name |
| Software deployed on hardware | Behavior deployed on a node |

At the physical layer, keep behavior components under the physical system or another behavior, and deploy them onto nodes, rather than storing them inside nodes. Leave it to the engineer to decide how a decomposed behavior is deployed.

## How to work

1. **Say which layer you chose and why, before writing anything.** List the elements and ports you plan to create. Wait for the engineer's answer.
2. **Build in three steps:** elements, then ports, then connections. Check each step before the next.
3. **Ask about anything ambiguous.** A line with no direction or an unlabeled box is a question, not a guess.
4. **Keep the source's names,** so people recognize their own design.
5. **Report what was not converted.**
6. **Record the choices you made** where the engineer keeps their notes: the layer, the mappings and the questions they answered.

When the engineer corrects a choice, offer to add the correction to the team's guidelines. The next conversion then starts from what they already worked out.
